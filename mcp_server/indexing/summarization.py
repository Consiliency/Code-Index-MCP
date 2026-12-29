import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
import warnings
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from typing import (
    Any,
    AsyncIterator,
    Callable,
    ContextManager,
    Coroutine,
    Dict,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    cast,
)
from urllib.parse import urlsplit

import mcp.types as types
from mcp.shared.exceptions import MCPDeprecationWarning
from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS

from ..config import settings
from ..config.model_http import openai_client_options, refused_redirect
from ..config.settings import (
    ModelEndpointRefused,
    commercial_egress_allowed,
    endpoint_api_key,
    endpoint_egress_allowed,
    endpoint_is_self_hosted,
    hosted_api_key,
    is_known_hosted_endpoint,
    learned_models_allowed,
    permitted_api_key,
    profile_endpoint_setting,
    shown_address,
    summaries_off_reason,
)
from ..indexing.lock_registry import WriteGate
from ..setup.semantic_preflight import (
    EnrichmentModelResolution,
    chat_token_limit,
    resolve_enrichment_model,
)
from ..storage.sqlite_store import SOURCE_CHUNKS, SQLiteStore, assert_chunk_scheme_readable
from .decision_policy import SummaryFixture
from .summary_decisions import (
    Evidence,
    LocalDescription,
    Predecessor,
    Prior,
    SummaryWork,
    partition,
    verified_evidence,
)

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are a concise code documentation assistant. "
    "Respond with exactly 2 sentences summarizing the code chunk: "
    "what it does, its key inputs/parameters, and what it returns or produces."
)

_USER_PROMPT_TEMPLATE = (
    "Describe this {language} code chunk in 2 concise sentences. "
    "Cover: what it does, its inputs/parameters, and what it returns or produces. "
    "Do not repeat the code. Do not output code.\n\n"
    "{parent_context}"
    "{file_context}"
    "Code chunk '{symbol}' (lines {start}-{end}):\n```{language}\n{content}\n```"
)

# Max characters of the surrounding file to include as context (~100k tokens ≈ 400k chars,
# but we keep it conservative to leave room for the chunk itself and the response.
_MAX_FILE_CONTEXT_CHARS = 60_000
_DOC_FILE_CONTEXT_CHARS = 8_000
_DOC_CONTEXT_LANGUAGES = {"markdown", "plaintext", "text", "rst"}
_DOC_PROCESS_SCOPE_CHUNK_LIMIT = 16
_REPO_SCOPE_DOC_PROCESS_SCOPE_CHUNK_LIMIT = 4
_REPO_SCOPE_DOC_FILE_CHUNK_WINDOW = 1
_REPO_SCOPE_FILE_LIMIT = 1
_DOC_TOPOLOGICAL_RECOVERY_CHUNK_LIMIT = 4
# Keep stopped, provider-only children alive until their cancellation handlers finish.
_STOPPED_GENERATIONS: set[asyncio.Task] = set()

# Transports of the direct providers. BAML also uses the Cerebras endpoint and key,
# with this model (baml_src/summarization.baml).
_CEREBRAS_URL = "https://api.cerebras.ai/v1"
_ANTHROPIC_URL = "https://api.anthropic.com/v1"
_OPENAI_URL = "https://api.openai.com/v1"
_BAML_MODEL = "gpt-oss-120b"

# Files larger than this (in characters) skip the single-batch API call and fall back
# to the topological per-chunk path.
_BATCH_FILE_SIZE_THRESHOLD = 400_000
_PROFILE_BATCH_CHUNK_COUNT = 64

# A blocking /models request can outlive the operation even with a socket
# timeout. Reserve before submitting so there is no backlog of stale probes.
_PROBE_WORKERS = 2
_PROBE_POOL = ThreadPoolExecutor(max_workers=_PROBE_WORKERS, thread_name_prefix="summary-probe")
_PROBE_SLOTS = threading.BoundedSemaphore(_PROBE_WORKERS)
# The interpreter joins a running probe at exit, so ``timeout_s`` may only shorten
# this. It must stay below ``_EXIT_GRACE_SECONDS`` in ``stdio_runner``.
_PROBE_TIMEOUT_SECONDS = 10.0


class _ProbeTimeout(TimeoutError):
    """Resolution did not complete in time to authorize a profile send."""


class _ProbeBusy(_ProbeTimeout):
    """All resolver slots are still occupied."""


class FileTooLargeError(Exception):
    """Raised when a file exceeds the batch summarization size limit."""


def _stop_requested(cancel_check: Optional[Callable[[], bool]]) -> bool:
    return cancel_check is not None and bool(cancel_check())


def _stop_kwargs(cancel_check: Optional[Callable[[], bool]]) -> Dict[str, Any]:
    """Forward a stop check only when one is set, so default calls stay unchanged."""
    return {} if cancel_check is None else {"cancel_check": cancel_check}


@dataclass(frozen=True)
class GeneratedSummary:
    """Immutable normalized summary generated for one chunk."""

    chunk_id: str
    summary: str
    provider_name: str | None = None
    llm_model: str | None = None
    origin: str | None = None


def _normalize_generated_summaries(items: Sequence[Any]) -> Tuple[GeneratedSummary, ...]:
    normalized = []
    for item in items:
        if isinstance(item, GeneratedSummary):
            normalized.append(item)
            continue
        chunk_id = getattr(item, "chunk_id", None)
        summary = getattr(item, "summary", None)
        if not isinstance(chunk_id, str) or not isinstance(summary, str):
            raise TypeError("Generated summaries require string chunk_id and summary fields")
        normalized.append(GeneratedSummary(chunk_id=chunk_id, summary=summary))
    return tuple(normalized)


def _accepted_summaries(
    items: Sequence[Any], chunks: Sequence[dict]
) -> tuple[GeneratedSummary, ...]:
    """Accept only unique nonempty answers to this request, in selection order."""
    counts = Counter(item.chunk_id for item in items)
    unique = {
        item.chunk_id: item for item in items if counts[item.chunk_id] == 1 and item.summary.strip()
    }
    ordered = tuple(unique[c["chunk_id"]] for c in chunks if c["chunk_id"] in unique)
    if len(ordered) < len(items) and (tally := _CALL_TALLY.get()):
        tally.work.fallback("invalid_generation", len(items) - len(ordered))
    return _normalize_generated_summaries(ordered)


def _symbol_name(
    symbol_map: Dict[int, str],
    chunk: Dict[str, Any],
    fallback: str = "unknown",
) -> str:
    symbol_id = chunk.get("symbol_id")
    mapped = symbol_map.get(symbol_id) if isinstance(symbol_id, int) else None
    return mapped or str(chunk.get("node_type") or fallback)


@dataclass(frozen=True)
class SummaryGenerationResult:
    """Structured result for authoritative summary generation."""

    chunks_attempted: int = 0
    summaries_written: int = 0
    authoritative_chunks: int = 0
    missing_chunk_ids: Tuple[str, ...] = field(default_factory=tuple)
    files_attempted: int = 0
    files_summarized: int = 0
    batches_processed: int = 0
    remaining_chunks: int = 0
    scope_drained: bool = True
    blocked_call_reason: Optional[str] = None
    blocked_call_file_path: Optional[str] = None
    blocked_call_chunk_ids: Tuple[str, ...] = field(default_factory=tuple)
    blocked_call_timeout_seconds: Optional[float] = None
    cancelled: bool = False
    summaries: Tuple[GeneratedSummary, ...] = field(default_factory=tuple)
    #: A write fence refused at least one write: the target generation was
    #: fenced or replaced by a staged rebuild, so those summaries were not
    #: stored (Consiliency/Code-Index-MCP#145).
    write_fenced: bool = False
    #: Another writer held the repository writer lock at a write while the
    #: generation was unchanged; those summaries were not stored and the call
    #: is retryable (#145).
    write_busy: bool = False
    #: Only this call’s committed rows. Concurrent completions affect coverage only.
    summaries_committed: int = 0
    work: SummaryWork = field(default_factory=SummaryWork)
    local_descriptions: tuple[LocalDescription, ...] = ()
    # Internal provenance only. A null model with positive commits means
    # mixed or unknown attribution, and must stay null across later passes.
    committed_model: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "missing_chunk_ids", tuple(self.missing_chunk_ids))
        object.__setattr__(self, "blocked_call_chunk_ids", tuple(self.blocked_call_chunk_ids))
        object.__setattr__(self, "summaries", _normalize_generated_summaries(self.summaries))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "chunks_attempted": self.chunks_attempted,
            "summaries_written": self.summaries_written,
            "authoritative_chunks": self.authoritative_chunks,
            "missing_chunk_ids": list(self.missing_chunk_ids),
            "files_attempted": self.files_attempted,
            "files_summarized": self.files_summarized,
            "batches_processed": self.batches_processed,
            "remaining_chunks": self.remaining_chunks,
            "scope_drained": self.scope_drained,
            "blocked_call_reason": self.blocked_call_reason,
            "blocked_call_file_path": self.blocked_call_file_path,
            "blocked_call_chunk_ids": list(self.blocked_call_chunk_ids),
            "blocked_call_timeout_seconds": self.blocked_call_timeout_seconds,
            "cancelled": self.cancelled,
            "write_fenced": self.write_fenced,
            "write_busy": self.write_busy,
            "summaries_committed": self.summaries_committed,
            "work": self.work.to_dict(),
            "local_descriptions": [vars(item).copy() for item in self.local_descriptions],
            "summaries": [
                {"chunk_id": item.chunk_id, "summary": item.summary} for item in self.summaries
            ],
        }


def merge_committed_model(
    previous: str | None, committed: int, result: SummaryGenerationResult
) -> str | None:
    """Combine attribution for disjoint commits, ignoring zero-write passes."""
    if not getattr(result, "summaries_committed", 0):
        return previous
    model = getattr(result, "committed_model", None)
    return model if not committed or previous == model else None


def _topological_order(chunks: List[Dict]) -> List[str]:
    """Return chunk_ids in topological order — leaves (innermost scopes) first.

    Kahn's algorithm over the parent→child relationship.  Any cycles (rare in
    practice) are appended at the end in their original order.
    """
    chunk_map = {c["chunk_id"]: c for c in chunks}
    children: Dict[str, List[str]] = {cid: [] for cid in chunk_map}
    parent_of: Dict[str, Optional[str]] = {}
    for c in chunks:
        cid = c["chunk_id"]
        pid = c.get("parent_chunk_id")
        parent_of[cid] = pid
        if pid and pid in children:
            children[pid].append(cid)

    in_degree = {
        cid: (1 if parent_of.get(cid) and parent_of[cid] in chunk_map else 0) for cid in chunk_map
    }
    queue: List[str] = [cid for cid, deg in in_degree.items() if deg == 0]
    order: List[str] = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for child in children.get(node, []):
            in_degree[child] -= 1
            if in_degree[child] == 0:
                queue.append(child)

    seen = set(order)
    order.extend(cid for cid in chunk_map if cid not in seen)
    return order


@dataclass
class _WriteTally:
    """Writes made by one summarization call (Consiliency/Code-Index-MCP#145)."""

    committed: int = 0
    committed_model: str | None = None
    fenced: int = 0
    busy: int = 0
    work: SummaryWork = field(default_factory=SummaryWork)
    concurrent: set[str] = field(default_factory=set)
    deadline: float | None = None
    revoked: bool = False
    pending: GeneratedSummary | None = None
    decision_done: bool = False
    #: Failed transports as (endpoint, credential identity, model). No identity
    #: or model means the whole endpoint is out. Never holds a credential value.
    outages: set[tuple[str, str | None, str | None]] = field(default_factory=set)
    #: The operator's own server redirected a request. No other provider may get its text.
    redirected: bool = False
    batch_send_check: Callable[[], bool] | None = None
    #: Makes credential identities meaningless outside this operation.
    credential_salt: bytes = field(default_factory=lambda: os.urandom(32), repr=False)

    def credential_identity(self, credential: str) -> str:
        """Compare one sent key with another without keeping either."""
        return hmac.new(self.credential_salt, os.fsencode(credential), "sha256").hexdigest()


#: The innermost active call's tally. Each call opens its own, and asyncio
#: tasks copy the context, so concurrent calls on one writer never see each
#: other's writes (unlike a delta of the writer's cumulative counters).
_CALL_TALLY: ContextVar[Optional[_WriteTally]] = ContextVar("summary_write_tally", default=None)


@contextmanager
def _call_tally() -> Iterator[_WriteTally]:
    tally = _WriteTally()
    token = _CALL_TALLY.set(tally)
    try:
        yield tally
    finally:
        _CALL_TALLY.reset(token)


def _one_operation[**P, R](
    call: Callable[P, Coroutine[Any, Any, R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Give a standalone call its own tally. A call inside an operation shares the caller's."""

    @wraps(call)
    async def scoped(*args: P.args, **kwargs: P.kwargs) -> R:
        if _CALL_TALLY.get() is not None:
            return await call(*args, **kwargs)
        with _call_tally():
            return await call(*args, **kwargs)

    return scoped


def _endpoint(url: str) -> str:
    """Name one endpoint the same way for every route which can reach it."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return url
    host = (parts.hostname or "").rstrip(".")
    return f"{parts.scheme}://{host}:{port}{parts.path.rstrip('/')}"


def _record_outage(
    url: str, credential: str, model: str, exc: Exception, *, batch: bool = False
) -> None:
    """Remember a transport failure for the rest of this operation.

    Each provider call can already include retries. Repeating an outage per
    chunk can exhaust the file deadline and lose successful fallbacks. A batch
    timeout or server error still permits a smaller request.

    ``credential`` is the value this request sent. Its variable may have
    changed since, and another variable may hold the same value.
    """
    tally = _CALL_TALLY.get()
    if tally is None:
        return
    import httpx
    from openai import APIConnectionError, APITimeoutError

    unreachable = isinstance(exc, (APIConnectionError, httpx.TransportError))
    timed_out = isinstance(exc, (APITimeoutError, httpx.TimeoutException))
    failure = getattr(exc, "value", None)
    if failure is not None:  # A BamlError wraps the generated, typed failure.
        from baml_sdk.ai.errors import NetworkFailure
        from baml_sdk.baml.errors import Timeout

        unreachable = isinstance(failure, NetworkFailure)
        timed_out = isinstance(failure, Timeout)
    source = failure or getattr(exc, "response", None) or exc
    status = getattr(source, "status_code", None)
    if status == 429:
        tally.outages.add((_endpoint(url), tally.credential_identity(credential), model))
    elif timed_out or (status is not None and status >= 500):
        if not batch:
            tally.outages.add((_endpoint(url), None, None))
    elif unreachable and status is None:
        tally.outages.add((_endpoint(url), None, None))


def _transport_failed(url: str, credential: str, model: str) -> bool:
    """Whether this operation already saw the same transport fail, on any route."""
    tally = _CALL_TALLY.get()
    if tally is None or not tally.outages:
        return False
    endpoint = _endpoint(url)
    limited = (endpoint, tally.credential_identity(credential), model)
    return (endpoint, None, None) in tally.outages or limited in tally.outages


def _provider_key(name: str) -> str | None:
    """Return a configured key. A blank or placeholder one is missing: it would still be sent."""
    key = os.environ.get(name)
    if name == "OPENAI_API_KEY" and key and key.strip():
        # The SDK can point this route at the operator's own server, which may need no real key.
        if endpoint_is_self_hosted(os.getenv("OPENAI_BASE_URL", _OPENAI_URL)):
            return key
    return hosted_api_key(key)


def _commercial_allowed() -> bool:
    return commercial_egress_allowed() and learned_models_allowed()


def _generation_call(targets: int = 1) -> None:
    tally = _CALL_TALLY.get()
    if tally is not None:
        tally.work.generation_calls += 1
        tally.work.generation_targets += targets


# Only the transport knows when client and request preparation has completed.
# Keep admission and target count local to this invocation, including nested calls.
_PROVIDER_REQUEST: ContextVar[tuple[Callable[[], bool] | None, int | None]] = ContextVar(
    "summary_provider_request", default=(None, None)
)


@contextmanager
def _provider_request(
    check: Callable[[], bool] | None, batch_size: int | None = None
) -> Iterator[None]:
    token = _PROVIDER_REQUEST.set((check, batch_size))
    try:
        yield
    finally:
        _PROVIDER_REQUEST.reset(token)


async def _dispatch_provider(
    send: Callable[..., Any],
    /,
    *args: Any,
    transport: tuple[str, str, str] | None = None,
    **kwargs: Any,
) -> Any:
    """Recheck admission and count only a send that actually starts.

    ``transport`` is the endpoint, the credential value held by the prepared
    request and the model. Its failure is remembered, and never repeated.
    """
    check, batch_size = _PROVIDER_REQUEST.get()
    if _stop_requested(check):
        raise _SendStopped
    if transport and _transport_failed(*transport):
        raise _TransportSkipped
    _generation_call(batch_size if batch_size is not None else 1)
    try:
        return await send(*args, **kwargs)
    except Exception as exc:
        if transport:
            _record_outage(*transport, exc, batch=batch_size is not None)
        if refusal := refused_redirect(exc):
            # Callers log only the type of a failure, so give the reason here, once.
            logger.warning("Summary request refused. %s", refusal)
            if tally := _CALL_TALLY.get():
                tally.redirected = True
                if transport:
                    tally.outages.add((_endpoint(transport[0]), None, None))
            raise refusal from None
        raise


class _SendStopped(Exception):
    """A prepared provider request lost admission before dispatch."""


class _TransportSkipped(Exception):
    """This operation already saw the same prepared request fail."""


@asynccontextmanager
async def _cerebras_client(api_key: str) -> AsyncIterator[Any]:
    """Hold one key for a BAML call, with the client settings of baml_src/summarization.baml.

    BAML reads a key's variable when it sends, so a rotation after the call
    starts would pair its failure with a key which was never sent. Give the call
    its own variable. A literal key would reach an opt-in BAML recording.
    """
    from baml_sdk.baml import env
    from baml_sdk.vendor.openai import GenericClient

    name = f"MCP_BAML_KEY_{os.urandom(8).hex()}"
    os.environ[name] = api_key
    try:
        yield await GenericClient.new(
            _BAML_MODEL, base_url=_CEREBRAS_URL, api_key=await env.ref(name), max_tokens=4096
        )
    finally:
        os.environ.pop(name, None)


def _database_identity(path: str) -> tuple[int, int] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def stored_prompt_fingerprint(connection: sqlite3.Connection, profile_id: str) -> str | None:
    """Return the prompt that most of the profile's stored summaries were written with."""
    row = connection.execute(
        "SELECT prompt_fingerprint FROM chunk_summaries "
        "WHERE profile_id=? AND is_authoritative=1 AND prompt_fingerprint IS NOT NULL "
        "GROUP BY prompt_fingerprint ORDER BY COUNT(*) DESC LIMIT 1",
        (profile_id,),
    ).fetchone()
    return row[0] if row else None


def _stored_prompt_fingerprint(db_path: str, profile_id: str) -> str | None:
    """The same for an index file, which may not exist yet."""
    if _database_identity(db_path) is None:
        return None
    with closing(sqlite3.connect(db_path)) as connection:
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunk_summaries'"
        ).fetchone():
            return None
        return stored_prompt_fingerprint(connection, profile_id)


class _SummaryGuard:
    """Bind sends and a later transaction to one admission, without holding a lock over I/O."""

    def __init__(
        self,
        writer: "ChunkWriter",
        fence: Callable[[], ContextManager[Any]] | None,
        cancel_check: Callable[[], bool] | None,
        identity: tuple[int, int] | None = None,
    ) -> None:
        self.writer = writer
        self.fence = fence
        self.cancel_check = cancel_check
        self.identity = identity or _database_identity(writer.db_path)
        self.refusal: str | None = None

    def stale(self) -> bool:
        """Check identity even inside BEGIN IMMEDIATE. Never re-enter the writer lock."""
        if self.refusal:
            return True
        if (
            self.identity is None
            or self.identity != _database_identity(self.writer.db_path)
            or (self.writer.generation_current and not self.writer.generation_current())
        ):
            self.writer._record_refusal(WriteGate.FENCED)
            self.refusal = "write_fenced"
        return self.refusal is not None

    def stop_reason(self) -> str:
        return self.refusal or "cancelled"

    def stop(self) -> bool:
        """A busy or fenced preflight stops this attempt, independently of cancellation."""
        if _stop_requested(self.cancel_check) or self.stale():
            return True
        if self.fence is None:
            return False
        with self.writer._fenced_write(self.fence) as gate:
            if not gate:
                self.refusal = "writer_busy" if gate is WriteGate.BUSY else "write_fenced"
        return self.stale()


class ChunkWriter:
    """Base interface for semantic chunk summarization.

    Each chunk tries the permitted paths in order until one returns text:
    1. The configured profile endpoint — if the profile sets ``base_url``.
    2. BAML ``SummarizeChunkAlone`` — if ``CEREBRAS_API_KEY`` is set.
    3. Direct LLM API — if ``CEREBRAS_API_KEY``, ``ANTHROPIC_API_KEY`` or
       ``OPENAI_API_KEY`` is set in the environment.
    4. MCP ``sampling/createMessage`` — if the connected client declares
       sampling capability (e.g. Cursor).

    If the operator's own server is refused, for its key or for redirecting a request to
    another host, no other path is tried. If the profile sets ``summarization.enabled`` to
    false, no path is tried at all.

    A busy or timed-out model probe stops the attempt. A batch timeout or
    server error still permits a smaller single-chunk request.
    """

    finish_in_flight = False
    finish_started_transaction = False
    #: The operator's own server redirected the model probe. No other provider may get text.
    _probe_redirected = False

    def __init__(
        self,
        db_path: str,
        qdrant_client: Any,
        session: Any = None,
        client_name: Optional[str] = None,
        summarization_config: Optional[Dict[str, Any]] = None,
        write_fence: Optional[Callable[[], ContextManager[bool]]] = None,
        decision_fixture: SummaryFixture | None = None,
    ):
        self.decision_fixture = decision_fixture
        self.predecessor: Predecessor | None = None
        self.generation_current: Callable[[], bool] | None = None
        self.db_path = db_path
        self._admitted_identity = _database_identity(db_path)
        self.qdrant_client = qdrant_client
        self.session = session
        self.client_name = client_name
        self.summarization_config = summarization_config or {}
        self._sqlite_store: Optional[SQLiteStore] = None
        self._profile_model_resolution: Optional[EnrichmentModelResolution] = None
        self._missing_key_logged = False
        #: Entered around every summary write, after the provider call
        #: returns: it yields a ``WriteGate`` (or a bool) and the write is
        #: skipped unless it is allowed. ``fenced_writes`` counts writes a
        #: staged rebuild made obsolete, ``busy_writes`` writes refused only
        #: because another writer held the lock (Consiliency/Code-Index-MCP#145).
        self.write_fence = write_fence
        self.fenced_writes = 0
        self.busy_writes = 0
        #: Rows this writer actually stored (``_persist_summary`` returned True).
        self.committed_writes = 0

    @contextmanager
    def _fenced_write(
        self, fence: Optional[Callable[[], ContextManager[Any]]] = None
    ) -> Iterator[WriteGate]:
        """Yield the fence's ``WriteGate`` for one write and count refusals."""
        fence = fence if fence is not None else self.write_fence
        if fence is None:
            yield WriteGate.ALLOWED
            return
        with fence() as decision:
            gate = WriteGate.of(decision)
            if not gate:
                self._record_refusal(gate)
            yield gate

    def _record_refusal(self, gate: WriteGate) -> None:
        tally = _CALL_TALLY.get()
        if gate is WriteGate.FENCED:
            self.fenced_writes += 1
            if tally is not None:
                tally.fenced += 1
        elif gate is WriteGate.BUSY:
            self.busy_writes += 1
            if tally is not None:
                tally.busy += 1

    def _get_sqlite_store(self) -> SQLiteStore:
        if self._sqlite_store is None:
            self._sqlite_store = SQLiteStore(self.db_path)
        return self._sqlite_store

    def _prompt_fingerprint(self) -> str:
        """Return the prompt that stored summaries must have been written with.

        With summaries switched off nothing can write new ones, and the settings may no longer
        name the endpoint. The stored summaries stay valid then, whatever is left there.
        """
        profile_id = self.summarization_config.get("profile_id")
        if profile_id and self.switched_off():
            if stored := _stored_prompt_fingerprint(self.db_path, str(profile_id)):
                return stored
        base_url = str(self.summarization_config.get("base_url", ""))
        if "@" in base_url or "?" in base_url:
            base_url = shown_address(base_url)  # Others stay exactly as stored summaries have them.
        payload = "\n".join(
            [
                _SYSTEM_PROMPT,
                _USER_PROMPT_TEMPLATE,
                base_url,
                str(self.summarization_config.get("model_name", "")),
                str(self.summarization_config.get("profile_id", "")),
            ]
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def switched_off(self) -> str | None:
        """Say that the profile switches summaries off, if it does."""
        return summaries_off_reason(self.summarization_config)

    def _profile_allowed(self) -> bool:
        """Whether profile and policy permit learned models and any configured endpoint now."""
        if self.switched_off():
            return False
        base_url = self.summarization_config.get("base_url")
        return learned_models_allowed() and (not base_url or endpoint_egress_allowed(str(base_url)))

    def _profile_model(self) -> str:
        if self._profile_model_resolution is not None:
            return self._profile_model_resolution.effective_model
        return str(self.summarization_config.get("model_name", "gpt-4o-mini"))

    def _resolve_effective_profile_model(
        self, *, deadline: float | None = None
    ) -> EnrichmentModelResolution:
        """Probe only. The background worker never publishes a cache entry."""
        cfg = self.summarization_config
        timeout = min(_PROBE_TIMEOUT_SECONDS, float(cfg.get("timeout_s", 10.0)))
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise _ProbeTimeout
        return resolve_enrichment_model(
            base_url=str(cfg["base_url"]),
            configured_model=str(cfg.get("model_name", "gpt-4o-mini")),
            api_key_env=str(cfg.get("api_key_env") or "OPENAI_API_KEY"),
            timeout_s=timeout,
        )

    async def _profile_resolution(
        self, cancel_check: Callable[[], bool] | None = None
    ) -> EnrichmentModelResolution | None:
        """Only the active owner can accept a result, after checking admission again."""
        if not self.summarization_config.get("base_url") or not self._profile_allowed():
            return None
        if self.profile_refusal():
            return None  # The request is refused too, so do not probe for its model.
        if self._profile_model_resolution is not None or _stop_requested(cancel_check):
            return self._profile_model_resolution

        tally = _CALL_TALLY.get()
        deadline = tally.deadline if tally else None
        if deadline is not None and time.monotonic() >= deadline:
            raise _ProbeTimeout
        if not _PROBE_SLOTS.acquire(blocking=False):
            raise _ProbeBusy
        try:
            kwargs = {} if deadline is None else {"deadline": deadline}
            probe = _PROBE_POOL.submit(self._resolve_effective_profile_model, **kwargs)
        except BaseException:
            _PROBE_SLOTS.release()
            raise
        probe.add_done_callback(lambda _: _PROBE_SLOTS.release())
        try:
            remaining = None if deadline is None else deadline - time.monotonic()
            async with asyncio.timeout(remaining):
                resolution = await asyncio.wrap_future(probe)
        except TimeoutError as exc:
            raise _ProbeTimeout from exc
        if _stop_requested(cancel_check) or not self._profile_allowed():
            return None
        if deadline is not None and time.monotonic() >= deadline:
            raise _ProbeTimeout
        self._profile_model_resolution = resolution
        if resolution and resolution.probe_redirected:
            self._probe_redirected = True
            logger.warning("Profile model probe failed. %s", resolution.probe_failure)
        return resolution

    def _build_summary_audit_metadata(
        self, *, model_name: str, provider_name: str, origin: str | None
    ) -> Dict[str, Any]:
        # Attribution must never start a probe, especially under a writer fence.
        profile = provider_name == "openai_compatible"
        base_url = self.summarization_config.get("base_url") if profile else None
        audit_metadata = {
            "provider_name": provider_name,
            "origin": origin,
            "llm_model": model_name,
            "profile_id": self.summarization_config.get("profile_id"),
            "base_url": shown_address(str(base_url)) if base_url else None,
            "prompt_fingerprint": self._prompt_fingerprint(),
        }
        resolution = self._profile_model_resolution
        if profile and resolution and resolution.effective_model == model_name:
            audit_metadata["configured_model_name"] = resolution.configured_model
            audit_metadata["effective_model_name"] = resolution.effective_model
            audit_metadata["model_resolution_strategy"] = resolution.resolution_strategy
            audit_metadata["considered_model_ids"] = list(resolution.available_models)
        return audit_metadata

    def _persist_summary(
        self,
        *,
        chunk_hash: str,
        file_id: int,
        chunk_start: int,
        chunk_end: int,
        symbol: Optional[str],
        summary_text: str,
        model_name: str,
        is_authoritative: bool,
        audit_metadata: dict[str, Any],
    ) -> bool:
        stored = bool(
            self._get_sqlite_store().store_chunk_summary(
                chunk_hash=chunk_hash,
                file_id=file_id,
                chunk_start=chunk_start,
                chunk_end=chunk_end,
                summary_text=summary_text,
                llm_model=model_name,
                symbol=symbol,
                is_authoritative=is_authoritative,
                provider_name=str(audit_metadata["provider_name"]),
                profile_id=(
                    str(audit_metadata["profile_id"]) if audit_metadata.get("profile_id") else None
                ),
                prompt_fingerprint=str(audit_metadata["prompt_fingerprint"]),
                audit_metadata=audit_metadata,
            )
        )
        return stored

    def _other_provider_allowed(self) -> bool:
        """Whether a provider other than the profile endpoint may receive source text now.

        Not if we refuse the operator's own server. Only a request that really failed may
        move on, or the refusal itself would send the text to somebody else. A known hosted
        API without a key could never answer, so its text may still go to the next provider.
        """
        if self.switched_off():
            return False
        tally = _CALL_TALLY.get()
        if self._probe_redirected or (tally and tally.redirected):
            return False
        base_url = str(self.summarization_config.get("base_url") or "")
        return _commercial_allowed() and (
            not base_url or is_known_hosted_endpoint(base_url) or not self.profile_refusal()
        )

    def _direct_refusal(self) -> str | None:
        """Say why the OpenAI route may not use its key, if that route would be next."""
        key = os.environ.get("OPENAI_API_KEY")
        if not key or _provider_key("CEREBRAS_API_KEY") or _provider_key("ANTHROPIC_API_KEY"):
            return None
        try:
            endpoint_api_key(os.getenv("OPENAI_BASE_URL") or _OPENAI_URL, key, "OPENAI_API_KEY")
        except ModelEndpointRefused as exc:
            return str(exc)
        return None

    def _has_sampling_capability(self) -> bool:
        """Return True if the connected MCP client supports sampling and may be used now."""
        if self.session is None or not self._other_provider_allowed():
            return False
        # The same rule for the operator's own server behind the OpenAI route.
        openai_url = os.getenv("OPENAI_BASE_URL")
        if openai_url and not is_known_hosted_endpoint(openai_url) and self._direct_refusal():
            return False
        # Protocol 2026-07-28 has no server-to-client requests: create_message
        # raises NoBackChannelError there even when the client advertises
        # sampling, so skip it rather than fail once per chunk (#132 review N2).
        protocol_version = getattr(self.session, "protocol_version", None)
        if (
            isinstance(protocol_version, str)
            and protocol_version not in HANDSHAKE_PROTOCOL_VERSIONS
        ):
            if not getattr(self, "_sampling_skip_logged", False):
                self._sampling_skip_logged = True
                logger.info(
                    "MCP sampling skipped: protocol %s has no server-to-client requests; "
                    "using the next summarization path",
                    protocol_version,
                )
            return False
        try:
            params = getattr(self.session, "client_params", None)
            caps = params.capabilities if params else None
            return caps is not None and caps.sampling is not None
        except Exception:
            return False

    def _has_direct_api(self) -> bool:
        """Return True if any direct LLM API key or profile endpoint is configured."""
        if not self._profile_allowed():
            return False
        if self.summarization_config.get("base_url") and not self.profile_refusal():
            return True
        return self._other_provider_allowed() and bool(
            _provider_key("CEREBRAS_API_KEY")
            or _provider_key("ANTHROPIC_API_KEY")
            or _provider_key("OPENAI_API_KEY")
        )

    def can_summarize(self) -> bool:
        """Return True if any summarization path is available."""
        return not self.switched_off() and (
            self._has_sampling_capability() or self._has_direct_api()
        )

    def refusal(self) -> str | None:
        """Say which setting keeps summaries, or a configured summary endpoint, from working."""
        return self.switched_off() or self.profile_refusal() or self._direct_refusal()

    async def _call_cerebras_api(self, system: str, prompt: str) -> str:
        """Call Cerebras inference API via the openai SDK (OpenAI-compatible)."""
        from openai import AsyncOpenAI

        model = self.summarization_config.get("cerebras_model", "llama3.1-8b")
        api_key = os.environ["CEREBRAS_API_KEY"]
        client = AsyncOpenAI(api_key=api_key, base_url=_CEREBRAS_URL)
        try:
            response = await _dispatch_provider(
                client.chat.completions.create,
                transport=(_CEREBRAS_URL, api_key, model),
                model=model,
                max_tokens=150,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            )
            return str(response.choices[0].message.content or "")
        finally:
            await client.close()

    async def _call_anthropic_api(self, system: str, prompt: str) -> str:
        """Call Anthropic API directly via httpx (no SDK required)."""
        import httpx

        api_key = os.environ["ANTHROPIC_API_KEY"]
        model = self.summarization_config.get("anthropic_model", "claude-haiku-4-5-20251001")
        async with httpx.AsyncClient() as client:

            async def post(*args: Any, **kwargs: Any) -> httpx.Response:
                response = await client.post(*args, **kwargs)
                response.raise_for_status()
                return response

            resp = await _dispatch_provider(
                post,
                f"{_ANTHROPIC_URL}/messages",
                transport=(_ANTHROPIC_URL, api_key, model),
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 150,
                    "system": system,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=30.0,
            )
            data = resp.json()
            return str(data["content"][0]["text"])

    async def _call_openai_api(self, system: str, prompt: str) -> str:
        """Call OpenAI API via the openai SDK."""
        from openai import AsyncOpenAI

        api_key = os.environ["OPENAI_API_KEY"]
        url = os.getenv("OPENAI_BASE_URL", _OPENAI_URL)
        model = self.summarization_config.get("openai_model", "gpt-5.4-nano")
        client = AsyncOpenAI(
            api_key=api_key, **openai_client_options(url, "OPENAI_BASE_URL", asynchronous=True)
        )
        try:
            response = await _dispatch_provider(
                client.chat.completions.create,
                transport=(url, api_key, model),
                model=model,
                **chat_token_limit(url, 150),
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
            )
            return str(response.choices[0].message.content or "")
        finally:
            await client.close()

    async def _profile_stop_after_resolution(
        self, cancel_check: Optional[Callable[[], bool]]
    ) -> bool:
        """Resolve the profile model first, then report whether a stop is set.

        ``_call_profile_api`` resolves the model before its completion call. Doing
        that resolution here (it is cached once it succeeds) means a stop that
        arrives during an uncached ``GET /models`` probe is seen before the
        completion starts. Without ``cancel_check`` nothing changes.
        """
        if cancel_check is None:
            return False
        if _stop_requested(cancel_check):
            return True
        await self._profile_resolution(cancel_check)
        return _stop_requested(cancel_check) or not self._profile_allowed()

    def _profile_credential(self) -> str:
        """Return the key a profile request would send right now, or refuse to send one."""
        api_key_env = str(self.summarization_config.get("api_key_env") or "OPENAI_API_KEY")
        base_url = str(self.summarization_config["base_url"])
        return permitted_api_key(
            base_url,
            os.environ.get(api_key_env),
            api_key_env,
            profile_endpoint_setting("SEMANTIC_ENRICHMENT_BASE_URL", "enrichment_api_base"),
        )

    def profile_refusal(self) -> str | None:
        """Say why the configured profile endpoint may not be used, and log it once."""
        if not self.summarization_config.get("base_url"):
            return None
        if not learned_models_allowed():
            return "Set MCP_DEPLOYMENT_PROFILE to a profile that permits learned models."
        try:
            self._profile_credential()
        except ModelEndpointRefused as exc:
            if not self._missing_key_logged:
                self._missing_key_logged = True
                logger.warning("Profile summarization is off. %s", exc)
            return str(exc)
        return None

    async def _call_profile_api(
        self, system: str, prompt: str, *, max_tokens: int = 150
    ) -> tuple[str, str]:
        """Call the profile-configured OpenAI-compatible endpoint."""
        if not self._profile_allowed():
            raise RuntimeError("Deployment policy forbids this summarization endpoint")
        from openai import AsyncOpenAI

        cfg = self.summarization_config
        base_url = cfg["base_url"]
        check, batch_size = _PROVIDER_REQUEST.get()
        if _stop_requested(check):
            raise _SendStopped
        await self._profile_resolution(check)
        if _stop_requested(check):
            raise _SendStopped
        if not self._profile_allowed():
            raise RuntimeError("Deployment policy forbids this summarization endpoint")
        model = self._profile_model()
        api_key = self._profile_credential()
        request_timeout = max(10.0, float(cfg.get("timeout_s", 10.0)) * 3)

        def stopped() -> bool:
            # Client construction can outlive the permission it started with.
            return _stop_requested(check) or not self._profile_allowed()

        client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=request_timeout,
            **openai_client_options(
                base_url,
                profile_endpoint_setting("SEMANTIC_ENRICHMENT_BASE_URL", "enrichment_api_base"),
                asynchronous=True,
            ),
        )
        try:
            with _provider_request(stopped, batch_size):
                response = await _dispatch_provider(
                    client.chat.completions.create,
                    transport=(base_url, api_key, model),
                    model=model,
                    **chat_token_limit(base_url, max_tokens),
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                )
            return str(response.choices[0].message.content or ""), model
        finally:
            await client.close()

    @_one_operation
    async def _call_direct_api(
        self,
        system: str,
        prompt: str,
        *,
        cancel_check: Optional[Callable[[], bool]] = None,
        route: Literal["all", "profile", "commercial"] = "all",
    ) -> tuple[Optional[str], Optional[str]]:
        """Try the profile endpoint, then one direct provider.

        Only the first of Cerebras, Anthropic and OpenAI with a key is ever used.
        A transport which already failed in this operation is not tried again.

        ``route`` limits the call to one half of that chain, so a caller that
        places another path between them never sends to the profile twice.

        With ``cancel_check``, no provider call starts once it returns true. A
        call already started runs to completion, including the SDK's own
        short retries.
        """
        if not self._profile_allowed():
            return None, None
        base_url = self.summarization_config.get("base_url")
        if (
            route != "commercial"
            and base_url
            and not self.profile_refusal()
            and not _transport_failed(base_url, self._profile_credential(), self._profile_model())
        ):
            if _stop_requested(cancel_check):
                return None, None
            try:
                # Resolve inside the try: a failed probe is handled like a failed
                # call, as it was when only _call_profile_api resolved the model.
                if await self._profile_stop_after_resolution(cancel_check):
                    return None, None
                with _provider_request(cancel_check):
                    return await self._call_profile_api(system, prompt)
            except _SendStopped:
                return None, None
            except _TransportSkipped:
                pass
            except _ProbeTimeout:
                raise
            except Exception as exc:
                logger.warning(
                    "Profile summarization endpoint failed (%s)",
                    type(exc).__name__,
                )

        def stopped() -> bool:
            return _stop_requested(cancel_check) or not self._other_provider_allowed()

        if route == "profile" or stopped():
            return None, None
        provider, _ = self._commercial_model()
        send = {
            "cerebras": self._call_cerebras_api,
            "anthropic": self._call_anthropic_api,
            "openai": self._call_openai_api,
        }[provider]
        if not _provider_key(f"{provider.upper()}_API_KEY"):
            return None, None
        try:
            with _provider_request(stopped):
                return await send(system, prompt), None
        except _SendStopped, _TransportSkipped:
            return None, None

    def _get_model_name(self, *, cancel_check: Optional[Callable[[], bool]] = None) -> str:
        if self.summarization_config.get("model_name"):
            resolution = self._profile_model_resolution
            if resolution is not None:
                return str(resolution.effective_model)
            return str(self.summarization_config["model_name"])
        return self._commercial_model()[1]

    def _commercial_model(self) -> tuple[str, str]:
        cfg = self.summarization_config
        if _provider_key("CEREBRAS_API_KEY"):
            return "cerebras", str(cfg.get("cerebras_model", "llama3.1-8b"))
        if _provider_key("ANTHROPIC_API_KEY"):
            return "anthropic", str(cfg.get("anthropic_model", "claude-haiku-4-5-20251001"))
        return "openai", str(cfg.get("openai_model", "gpt-5.4-nano"))

    def _build_api_file_context(
        self, *, language: str, file_content: str, chunk_content: str
    ) -> str:
        if not file_content:
            return ""
        normalized_language = (language or "").lower()
        max_chars = _MAX_FILE_CONTEXT_CHARS
        if normalized_language in _DOC_CONTEXT_LANGUAGES:
            max_chars = _DOC_FILE_CONTEXT_CHARS
        if len(chunk_content) > max_chars // 2:
            return ""

        trimmed = file_content[:max_chars]
        if len(file_content) > max_chars:
            trimmed += "\n... [file truncated for context window]"
        return (
            f"Full source file ({language}):\n```{language}\n{trimmed}\n```\n\n"
            f"Now summarize only the following chunk from that file:\n\n"
        )

    def _authoritative_text(self, chunk_hash: str) -> str | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT summary_text FROM chunk_summaries WHERE chunk_hash=? AND is_authoritative=1 "
                "AND profile_id IS ? AND prompt_fingerprint=?",
                (
                    chunk_hash,
                    self.summarization_config.get("profile_id"),
                    self._prompt_fingerprint(),
                ),
            ).fetchone()
        return str(row[0]) if row else None

    @_one_operation
    async def summarize_chunk(
        self,
        chunk_hash: str,
        file_id: int,
        chunk_start: int,
        chunk_end: int,
        symbol: str,
        content: str,
        language: str = "unknown",
        parent_context: str = "",
        file_content: str = "",
        is_authoritative: bool = False,
        cancel_check: Optional[Callable[[], bool]] = None,
        write_fence: Optional[Callable[[], ContextManager[bool]]] = None,
        persist: bool = True,
        pending: GeneratedSummary | None = None,
        decision_only: bool = False,
        decision_done: bool = False,
        admitted_identity: tuple[int, int] | None = None,
    ) -> Optional[str]:
        """Generate a summary for a code chunk and persist it to SQLite.

        Tries the configured profile endpoint first; then BAML
        ``SummarizeChunkAlone`` (Cerebras); then a direct LLM API call to the
        first of Cerebras, Anthropic and OpenAI with a key; then MCP sampling as
        the last fallback.

        *parent_context*: pre-computed summary of the enclosing scope, from
        the topological traversal — improves accuracy for nested symbols.

        *file_content*: the full source file text.  When provided, this is
        injected into the prompt so the model understands the chunk in its
        broader file context — especially valuable for cross-reference and
        import analysis. When omitted, an enforced local check that leaves the
        chunk to generation supplies the source it verified against the index.

        *cancel_check*: when set, it is consulted before every provider call
        in the profile → BAML → direct-API → sampling chain; once it returns true no
        further call starts and ``None`` is returned.

        Returns the summary text on success, ``None`` otherwise.
        """
        if not self.can_summarize():
            logger.debug(
                "Skipping summary: no sampling capability and no API key",
            )
            return None

        guard = None
        mode = settings.summary_decision_mode()
        if admitted_identity or (not is_authoritative and settings.summary_decisions_enabled(mode)):
            guard = _SummaryGuard(
                self, write_fence or self.write_fence, cancel_check, admitted_identity
            )
            if guard.stale():
                return None
        send_check = guard.stop if guard else cancel_check

        if (existing := self._authoritative_text(chunk_hash)) is not None:
            return existing

        if _stop_requested(cancel_check):
            return None
        if pending:
            return self._store_single(
                chunk_hash,
                file_id,
                chunk_start,
                chunk_end,
                symbol,
                pending,
                False,
                write_fence,
                cancel_check,
                guard,
            )
        enforced = mode is settings.DecisionMode.ENFORCE
        # A retry skips the finished decision, but generation still needs its context.
        if (
            guard
            and settings.summary_decisions_enabled(mode)
            and (not decision_done or (enforced and not decision_only))
        ):
            target = dict(
                chunk_id=chunk_hash,
                line_start=chunk_start,
                line_end=chunk_end,
                content=content,
                language=language,
            )
            snapshot, evidence = self._lazy_evidence(file_id, target)
            if evidence and enforced and not file_content:
                # Shadow stays observational, so only enforce may change the prompt.
                file_content = snapshot
            if evidence and not decision_done:
                tally = _CALL_TALLY.get()
                local, _ = await partition(
                    mode=mode,
                    chunks=[target],
                    source=snapshot,
                    evidence=evidence,
                    work=tally.work if tally else SummaryWork(),
                    deadline=time.monotonic() + 2,
                    cancel_check=send_check,
                    stop_reason=guard.stop_reason,
                    fixture=self.decision_fixture,
                )
                # A busy or fenced preflight leaves the local check unfinished.
                if tally and (tally.work.decision_attempts or (enforced and not guard.refusal)):
                    tally.decision_done = True
                if local or _stop_requested(send_check):
                    return None

        if decision_only:
            return None

        answer = await self._generate_chunk(
            chunk_hash,
            chunk_start,
            chunk_end,
            symbol,
            content,
            language,
            parent_context,
            file_content,
            send_check,
        )
        if (
            answer is None
            or (guard and guard.stale())
            or (not self.finish_in_flight and _stop_requested(cancel_check))
        ):
            return None
        if not persist:
            return answer.summary

        if tally := _CALL_TALLY.get():
            tally.work.generated_targets += 1
        return self._store_single(
            chunk_hash,
            file_id,
            chunk_start,
            chunk_end,
            symbol,
            answer,
            is_authoritative,
            write_fence,
            cancel_check,
            guard,
        )

    async def _generate_chunk(
        self,
        chunk_hash: str,
        chunk_start: int,
        chunk_end: int,
        symbol: str,
        content: str,
        language: str,
        parent_context: str,
        file_content: str,
        send_check: Callable[[], bool] | None,
    ) -> GeneratedSummary | None:
        """Generate without reading or writing a summary, retaining the actual route."""
        # Prompt without file context — used by MCP sampling (tight token budget).
        sampling_prompt = _USER_PROMPT_TEMPLATE.format(
            language=language,
            parent_context=parent_context,
            file_context="",
            symbol=symbol,
            start=chunk_start,
            end=chunk_end,
            content=content,
        )

        # File context injected for direct API calls (large context window).
        api_file_context = self._build_api_file_context(
            language=language,
            file_content=file_content,
            chunk_content=content,
        )

        # Fallback manual prompt for non-BAML direct API paths.
        api_prompt = _USER_PROMPT_TEMPLATE.format(
            language=language,
            parent_context=parent_context,
            file_context=api_file_context,
            symbol=symbol,
            start=chunk_start,
            end=chunk_end,
            content=content,
        )

        def answered(
            text: str | None, provider: str, model: str | None, origin: str
        ) -> GeneratedSummary | None:
            # Blank text is no summary, so the next permitted path may still answer.
            if not text or not text.strip():
                return None
            return GeneratedSummary(chunk_hash, text, provider, model, origin)

        async def direct(route: Literal["profile", "commercial"]) -> GeneratedSummary | None:
            try:
                text, profile_model = await self._call_direct_api(
                    _SYSTEM_PROMPT, api_prompt, route=route, **_stop_kwargs(send_check)
                )
            except _ProbeTimeout:
                raise
            except Exception as exc:
                logger.warning("Direct API summarization failed (%s)", type(exc).__name__)
                return None
            if profile_model:
                return answered(text, "openai_compatible", profile_model, "profile_single")
            provider, model = self._commercial_model()
            return answered(text, provider, model, "direct")

        # Path 1: the configured profile endpoint, with file context
        if (
            self.summarization_config.get("base_url")
            and self._has_direct_api()
            and not _stop_requested(send_check)
            and (answer := await direct("profile"))
        ):
            return answer

        # Path 2: BAML SummarizeChunkAlone (Cerebras, cache-friendly prompt structure)
        api_key = _provider_key("CEREBRAS_API_KEY")
        if (
            self._other_provider_allowed()
            and api_key
            and not _transport_failed(_CEREBRAS_URL, api_key, _BAML_MODEL)
            and not _stop_requested(send_check)
        ):
            try:
                from baml_sdk import SummarizeChunkAlone

                def stopped() -> bool:
                    return _stop_requested(send_check) or not self._other_provider_allowed()

                async with _cerebras_client(api_key) as client:
                    with _provider_request(stopped):
                        result = await _dispatch_provider(
                            SummarizeChunkAlone,
                            transport=(_CEREBRAS_URL, api_key, _BAML_MODEL),
                            client=client,
                            language=language,
                            symbol=symbol or "unknown",
                            line_start=chunk_start,
                            line_end=chunk_end,
                            content=content or "",
                            parent_context=parent_context or "",
                            file_context=api_file_context,
                        )
                if answer := answered(result.summary, "cerebras", _BAML_MODEL, "baml_single"):
                    return answer
            except _SendStopped:
                return None
            except Exception as exc:
                logger.warning(
                    "BAML SummarizeChunkAlone failed (%s), falling back to direct API",
                    type(exc).__name__,
                )

        # Path 3: Direct commercial API (Cerebras raw, Anthropic or OpenAI)
        if (
            self._has_direct_api()
            and not _stop_requested(send_check)
            and (answer := await direct("commercial"))
        ):
            return answer

        # Path 4: MCP sampling (client performs the inference, no file context)
        if self._has_sampling_capability() and not _stop_requested(send_check):
            try:
                # mcp 2.x marks sampling deprecated (SEP-2577) but it still works
                # on handshake-era connections; the warning is emitted when the
                # coroutine is created, so silence it only for that call.
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", MCPDeprecationWarning)
                    messages = [
                        types.SamplingMessage(
                            role="user",
                            content=types.TextContent(type="text", text=sampling_prompt),
                        )
                    ]
                    create_message = self.session.create_message
                    if _stop_requested(send_check):
                        return None
                    _generation_call()
                    sampling_call = create_message(
                        messages=messages, system_prompt=_SYSTEM_PROMPT, max_tokens=150
                    )
                result = await sampling_call
                content_block = result.content
                if hasattr(content_block, "text"):
                    text = content_block.text
                elif isinstance(content_block, list) and content_block:
                    first = content_block[0]
                    text = getattr(first, "text", str(first))
                else:
                    text = str(content_block)
                return answered(text, "mcp_sampling", result.model or None, "sampling")
            except Exception as exc:
                logger.warning("MCP sampling failed (%s)", type(exc).__name__)
        return None

    def _lazy_evidence(
        self, file_id: int, chunk: dict[str, Any]
    ) -> tuple[str, dict[str, Evidence]]:
        # Never read a search hit's path. Resolve the indexed ID in this queue
        # entry's own repository and require a full content hash match.
        try:
            with sqlite3.connect(self.db_path) as conn:
                row = conn.execute(
                    "SELECT r.path, f.relative_path, f.path, c.parent_chunk_id FROM files f "
                    "JOIN repositories r ON f.repository_id=r.id JOIN code_chunks c ON c.file_id=f.id "
                    "WHERE f.id=? AND c.chunk_id=? AND c.language='python' AND f.size<=65536",
                    (file_id, chunk["chunk_id"]),
                ).fetchone()
                if row:
                    root = Path(row[0]).resolve()
                    path = (root / row[1]).resolve()
                    if path.is_relative_to(root) and str(path) == row[2] and path.is_file():
                        with path.open("rb") as stream:
                            source = stream.read(65537).decode("utf-8")
                        chunk["parent_chunk_id"] = row[3]
                        return source, verified_evidence(conn, file_id, str(path), source, [chunk])
        except OSError, ValueError, sqlite3.Error:
            pass
        return "", {}

    def _store_single(
        self,
        chunk_hash: str,
        file_id: int,
        chunk_start: int,
        chunk_end: int,
        symbol: str,
        answer: GeneratedSummary,
        is_authoritative: bool,
        write_fence: Callable[[], ContextManager[bool]] | None,
        cancel_check: Callable[[], bool] | None,
        guard: _SummaryGuard | None,
    ) -> str | None:
        summary_text, model_name = answer.summary, answer.llm_model or "unknown"
        audit = self._build_summary_audit_metadata(
            model_name=model_name,
            provider_name=answer.provider_name or "unknown",
            origin=answer.origin,
        )
        if _stop_requested(cancel_check) or (guard and guard.stale()):
            if (tally := _CALL_TALLY.get()) and tally.busy:
                tally.pending = answer
            return None
        # The provider call may have taken long enough for a staged rebuild to
        # begin; check at the write itself (#145).
        with self._fenced_write(write_fence) as allowed:
            if not allowed:
                if allowed is WriteGate.BUSY and (tally := _CALL_TALLY.get()):
                    tally.pending = answer
                logger.info("Chunk summary not stored: index write %s", allowed.value)
                return None
            if guard and guard.stale():
                return None
            transaction = self._get_sqlite_store()._get_connection() if guard else nullcontext()
            with transaction as conn:
                if conn is not None:
                    conn.execute("BEGIN IMMEDIATE")
                if guard and (_stop_requested(cancel_check) or guard.stale()):
                    return None
                stored = self._persist_summary(
                    chunk_hash=chunk_hash,
                    file_id=file_id,
                    chunk_start=chunk_start,
                    chunk_end=chunk_end,
                    symbol=symbol,
                    summary_text=summary_text,
                    model_name=model_name or "unknown",
                    is_authoritative=is_authoritative,
                    audit_metadata=audit,
                )
                if guard and (_stop_requested(cancel_check) or guard.stale()):
                    assert conn is not None
                    conn.rollback()
                    return None
        if not stored:
            return None
        self.committed_writes += 1
        logger.info("Stored chunk summary via %s", model_name)
        return summary_text


class FileBatchSummarizer(ChunkWriter):
    """Summarizes all chunks of a file in a single BAML API call.

    For files that exceed ``_BATCH_FILE_SIZE_THRESHOLD`` characters the batch
    call first falls back to bounded profile-backed chunk windows when that
    recovery path is configured, and only then to the topological per-chunk
    path (same Kahn's-sort logic as ``ComprehensiveChunkWriter``, but
    operating on ``Dict`` rows rather than raw SQL tuples).
    """

    def _repo_scope_call_timeout_seconds(self) -> float:
        raw_timeout = self.summarization_config.get("call_timeout_s")
        if raw_timeout is None:
            raw_timeout = self.summarization_config.get("timeout_s", 10.0)
        try:
            timeout_seconds = float(raw_timeout)
        except TypeError, ValueError:
            timeout_seconds = 10.0
        return max(15.0, timeout_seconds * 3)

    def _blocked_call_result(
        self,
        *,
        reason: str,
        file_path: str,
        selected_chunks: List[Dict[str, Any]],
        remaining_chunks: List[Dict[str, Any]],
        existing_authoritative: int,
        timeout_seconds: Optional[float] = None,
    ) -> SummaryGenerationResult:
        return SummaryGenerationResult(
            chunks_attempted=len(selected_chunks),
            summaries_written=0,
            authoritative_chunks=existing_authoritative,
            missing_chunk_ids=tuple(chunk["chunk_id"] for chunk in remaining_chunks),
            files_attempted=1,
            files_summarized=0,
            remaining_chunks=len(remaining_chunks),
            scope_drained=False,
            blocked_call_reason=reason,
            blocked_call_file_path=file_path,
            blocked_call_chunk_ids=tuple(chunk["chunk_id"] for chunk in selected_chunks),
            blocked_call_timeout_seconds=timeout_seconds,
        )

    async def _await_summary_call_with_timeout(
        self,
        summary_call: Any,
        *,
        timeout_seconds: float,
    ) -> Sequence[Any]:
        """Bound the summary call and stop waiting once cancellation has been requested."""
        task = asyncio.create_task(summary_call)

        def consume_late_result(finished: asyncio.Task) -> None:
            _STOPPED_GENERATIONS.discard(finished)
            if not finished.cancelled():
                finished.exception()

        try:
            done, _ = await asyncio.wait({task}, timeout=timeout_seconds)
            if not done:
                raise TimeoutError
            return cast(Sequence[Any], task.result())
        finally:
            if not task.done():
                # No generation child owns persistence. Revoke follow-up sends
                # before cancellation, even on external cancellation before expiry.
                if tally := _CALL_TALLY.get():
                    tally.revoked = True
                _STOPPED_GENERATIONS.add(task)
                task.add_done_callback(consume_late_result)
                task.cancel()

    async def _recover_with_profile_or_topological(
        self,
        *,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Dict[int, str],
        warning_prefix: str,
        error: Exception,
        retry_profile_batch: bool = True,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Tuple[GeneratedSummary, ...]:
        logger.warning(
            "%s (%s), attempting recovery",
            warning_prefix,
            type(error).__name__,
        )
        if cancel_check is not None and cancel_check():
            return ()
        if tally := _CALL_TALLY.get():
            tally.work.fallback(
                "large_file" if isinstance(error, FileTooLargeError) else "batch_failure",
                len(chunks),
            )
        if retry_profile_batch and self.summarization_config.get("base_url"):
            try:
                return _normalize_generated_summaries(
                    await self._call_profile_batch_api(
                        file_id,
                        file_path,
                        file_content,
                        chunks,
                        symbol_map,
                        **_stop_kwargs(cancel_check),
                    )
                )
            except TimeoutError:
                raise
            except Exception as profile_exc:
                logger.warning(
                    "Profile batch fallback failed (%s), falling back to per-chunk path",
                    type(profile_exc).__name__,
                )
        return await self._summarize_topological(
            file_id,
            file_path,
            file_content,
            chunks,
            symbol_map,
            max_chunks=self._topological_recovery_chunk_limit(
                (chunks[0].get("language") or "unknown") if chunks else "unknown"
            ),
            cancel_check=cancel_check,
        )

    def _topological_recovery_chunk_limit(self, language: str) -> Optional[int]:
        normalized_language = (language or "").lower()
        if normalized_language in _DOC_CONTEXT_LANGUAGES:
            return _DOC_TOPOLOGICAL_RECOVERY_CHUNK_LIMIT
        return None

    def _parse_profile_batch_response(self, response_text: str) -> List[SimpleNamespace]:
        text = response_text.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3:
                text = "\n".join(lines[1:-1]).strip()

        try:
            payload = json.loads(text)
            summaries = payload.get("summaries")
            if not isinstance(summaries, list):
                raise ValueError("Profile batch response did not include a summaries list")
        except Exception:
            pair_pattern = re.compile(
                r'"chunk_id"\s*:\s*"(?P<chunk_id>[^"]+)"\s*,\s*"summary"\s*:\s*"(?P<summary>(?:[^"\\]|\\.)*)"',
                re.DOTALL,
            )
            fallback_parsed = []
            for match in pair_pattern.finditer(text):
                summary = json.loads(f'"{match.group("summary")}"')
                fallback_parsed.append(
                    SimpleNamespace(
                        chunk_id=match.group("chunk_id"),
                        summary=summary.strip(),
                    )
                )
            if fallback_parsed:
                return fallback_parsed
            raise

        parsed: List[SimpleNamespace] = []
        for item in summaries:
            if not isinstance(item, dict):
                continue
            chunk_id = item.get("chunk_id")
            summary = item.get("summary")
            if isinstance(chunk_id, str) and isinstance(summary, str):
                parsed.append(SimpleNamespace(chunk_id=chunk_id, summary=summary.strip()))
        return parsed

    async def _call_profile_batch_api(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Dict[int, str],
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> List[Any]:
        """Summarize ``chunks`` in profile batches of ``_PROFILE_BATCH_CHUNK_COUNT``.

        With ``cancel_check``, no batch starts once it returns true, and the
        summaries of batches that already completed are returned.
        """
        language = (chunks[0].get("language") or "unknown") if chunks else "unknown"
        summaries: list[GeneratedSummary] = []

        for offset in range(0, len(chunks), _PROFILE_BATCH_CHUNK_COUNT):
            if not self._profile_allowed() or await self._profile_stop_after_resolution(
                cancel_check
            ):
                break
            batch = chunks[offset : offset + _PROFILE_BATCH_CHUNK_COUNT]
            chunk_blocks = []
            for chunk in batch:
                symbol = _symbol_name(symbol_map, chunk)
                chunk_blocks.append(
                    "\n".join(
                        [
                            f"chunk_id: {chunk['chunk_id']}",
                            f"symbol: {symbol}",
                            f"lines: {chunk.get('line_start') or 1}-{chunk.get('line_end') or 1}",
                            f"content:\n```{language}\n{chunk.get('content') or ''}\n```",
                        ]
                    )
                )

            system = (
                "You summarize code/document chunks. "
                "Return strict JSON with shape "
                '{"summaries":[{"chunk_id":"...","summary":"..."}]}. '
                "Every summary must be exactly 2 concise sentences."
            )
            prompt = (
                f"File: {file_path}\n"
                f"Language: {language}\n"
                f"Summarize each chunk below and include every chunk_id exactly once.\n\n"
                + "\n\n".join(chunk_blocks)
            )
            if _stop_requested(cancel_check):
                break
            try:
                with _provider_request(cancel_check, len(batch)):
                    response_text, _model_name = await self._call_profile_api(
                        system, prompt, max_tokens=min(8000, max(600, len(batch) * 80))
                    )
                if (tally := _CALL_TALLY.get()) and tally.revoked:
                    return []
                parsed = self._parse_profile_batch_response(response_text)
                accepted = _accepted_summaries(parsed, batch)
                if not accepted:
                    raise ValueError("Profile batch response had no usable summaries")
            except _SendStopped:
                break
            except TimeoutError:
                raise
            except Exception:
                if (tally := _CALL_TALLY.get()) and tally.revoked:
                    return []
                if not offset:
                    raise
                if tally := _CALL_TALLY.get():
                    tally.work.fallback("profile_recovery", len(chunks) - offset)
                # Earlier windows already succeeded. Never send those again.
                tail = await self._summarize_topological(
                    file_id,
                    file_path,
                    file_content,
                    chunks[offset:],
                    symbol_map,
                    max_chunks=self._topological_recovery_chunk_limit(language),
                    cancel_check=cancel_check,
                )
                return [*summaries, *tail]
            summaries.extend(
                replace(
                    item,
                    provider_name="openai_compatible",
                    llm_model=_model_name,
                    origin="profile_batch",
                )
                for item in accepted
            )

        return summaries

    async def _call_batch_api(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Dict[int, str],
    ) -> Sequence[Any]:
        """Call BAML SummarizeFileChunks for all chunks in a single request.

        Raises ``FileTooLargeError`` when *file_content* exceeds the threshold,
        and ``RuntimeError`` when policy or a missing key makes the route
        unavailable, so callers can switch to the per-chunk fallback.
        """
        if not self._other_provider_allowed():
            raise RuntimeError(
                self.profile_refusal() or "Deployment policy forbids commercial summarization"
            )
        if len(file_content) > _BATCH_FILE_SIZE_THRESHOLD:
            raise FileTooLargeError(
                f"{file_path} ({len(file_content):,} chars) exceeds batch threshold "
                f"({_BATCH_FILE_SIZE_THRESHOLD:,} chars)"
            )
        api_key = _provider_key("CEREBRAS_API_KEY")
        if not api_key:
            raise RuntimeError("BAML batch summarization requires CEREBRAS_API_KEY")

        from baml_sdk import ChunkInput, SummarizeFileChunks

        language = (chunks[0].get("language") or "unknown") if chunks else "unknown"
        chunk_inputs = [
            ChunkInput(
                chunk_id=c["chunk_id"],
                symbol=_symbol_name(symbol_map, c),
                node_type=c.get("node_type") or "unknown",
                line_start=c.get("line_start") or 1,
                line_end=c.get("line_end") or 1,
                content=c.get("content") or "",
            )
            for c in chunks
        ]

        tally = _CALL_TALLY.get()

        def stopped() -> bool:
            # Imports and request construction can outlive the admitted generation.
            return (
                tally is not None and _stop_requested(tally.batch_send_check)
            ) or not self._other_provider_allowed()

        try:
            async with _cerebras_client(api_key) as client:
                with _provider_request(stopped, len(chunks)):
                    result = await _dispatch_provider(
                        SummarizeFileChunks,
                        transport=(_CEREBRAS_URL, api_key, _BAML_MODEL),
                        client=client,
                        language=language,
                        file_path=file_path,
                        file_content=file_content,
                        chunks=chunk_inputs,
                    )
        except _SendStopped:
            return ()
        return tuple(
            replace(item, provider_name="cerebras", llm_model=_BAML_MODEL, origin="baml_batch")
            for item in _normalize_generated_summaries(result.summaries)
        )

    async def _summarize_topological(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Dict[int, str],
        max_chunks: Optional[int] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Tuple[GeneratedSummary, ...]:
        """Per-chunk fallback: summarize in topological order (leaves first).

        ``cancel_check`` is consulted before each per-chunk provider call; once
        it returns true no further call starts, and the summaries of calls that
        already completed are returned for the outer batch to persist once.
        """
        order = _topological_order(chunks)
        if max_chunks is not None:
            order = order[:max_chunks]
        chunk_map = {c["chunk_id"]: c for c in chunks}
        stored_summaries: Dict[str, str] = {}
        results: List[GeneratedSummary] = []

        for chunk_id in order:
            if cancel_check is not None and cancel_check():
                break
            c = chunk_map[chunk_id]
            symbol = _symbol_name(symbol_map, c)

            parent_context = ""
            pid = c.get("parent_chunk_id")
            if pid and pid in stored_summaries:
                parent_chunk = chunk_map.get(pid)
                parent_sym = (
                    (_symbol_name(symbol_map, parent_chunk, "parent")) if parent_chunk else "parent"
                )
                parent_context = (
                    f"Context from enclosing scope ({parent_sym}): " f"{stored_summaries[pid]}\n\n"
                )

            try:
                if (existing := self._authoritative_text(chunk_id)) is not None:
                    stored_summaries[chunk_id] = existing
                    if tally := _CALL_TALLY.get():
                        tally.concurrent.add(chunk_id)
                    continue
                answer = await self._generate_chunk(
                    chunk_id,
                    c.get("line_start") or 1,
                    c.get("line_end") or 1,
                    symbol,
                    c.get("content") or "",
                    c.get("language") or "unknown",
                    parent_context,
                    file_content,
                    cancel_check,
                )
                if answer:
                    stored_summaries[chunk_id] = answer.summary
                    results.append(answer)
            except _ProbeTimeout:
                raise
            except Exception as exc:
                logger.error("Failed to summarize chunk (%s)", type(exc).__name__)

        return tuple(results)

    async def summarize_file_chunks(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Optional[Dict[int, str]] = None,
        persist: bool = True,
        max_chunks: Optional[int] = None,
        call_timeout_seconds: Optional[float] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        deadline: float | None = None,
    ) -> SummaryGenerationResult:
        """Summarize all chunks of a file; see ``_summarize_file_chunks``.

        The result's ``write_fenced``, ``write_busy`` and
        ``summaries_committed`` come from this call's own write tally (#145).
        """
        with _call_tally() as tally:
            result = await self._summarize_file_chunks(
                file_id=file_id,
                file_path=file_path,
                file_content=file_content,
                chunks=chunks,
                symbol_map=symbol_map,
                persist=persist,
                max_chunks=max_chunks,
                call_timeout_seconds=call_timeout_seconds,
                deadline=deadline,
                cancel_check=cancel_check,
            )
        return replace(
            result,
            write_fenced=tally.fenced > 0,
            write_busy=tally.busy > 0,
            summaries_committed=tally.committed,
            committed_model=tally.committed_model,
            work=tally.work,
        )

    async def _summarize_file_chunks(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: List[Dict],
        symbol_map: Optional[Dict[int, str]] = None,
        persist: bool = True,
        max_chunks: Optional[int] = None,
        call_timeout_seconds: Optional[float] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        deadline: float | None = None,
    ) -> SummaryGenerationResult:
        """Summarize all chunks of a file, preferring the batch API path.

        Filters already-authoritative chunks, calls ``_call_batch_api``, and
        handles ``FileTooLargeError`` by trying bounded profile-batch recovery
        before delegating to the topological per-chunk path. Persists to
        ``chunk_summaries`` with
        ``is_authoritative=1`` when *persist* is ``True``.

        Returns one ``SummaryGenerationResult`` for every outcome.
        """
        started = time.monotonic()
        call_timeout_seconds = (
            call_timeout_seconds
            if call_timeout_seconds is not None
            else self._repo_scope_call_timeout_seconds()
        )

        if deadline is not None:
            call_timeout_seconds = min(call_timeout_seconds, max(0.0, deadline - started))
        deadline = started + call_timeout_seconds

        if symbol_map is None:
            symbol_map = {}

        mode = settings.summary_decision_mode()
        guard = _SummaryGuard(self, self.write_fence, cancel_check, self._admitted_identity)
        if guard.stale():
            return self._blocked_call_result(
                reason="write_fenced",
                file_path=file_path,
                selected_chunks=chunks,
                remaining_chunks=chunks,
                existing_authoritative=0,
            )
        send_check = guard.stop

        # Filter already-authoritative chunks.
        with sqlite3.connect(self.db_path) as conn:
            auth_hashes = {
                row[0]
                for row in conn.execute(
                    "SELECT chunk_hash FROM chunk_summaries WHERE is_authoritative=1 "
                    "AND profile_id IS ? AND prompt_fingerprint=?",
                    (self.summarization_config.get("profile_id"), self._prompt_fingerprint()),
                ).fetchall()
            }

        chunks = [dict(c) for c in chunks]
        if len({c["chunk_id"] for c in chunks}) != len(chunks):
            return self._blocked_call_result(
                reason="duplicate_target",
                file_path=file_path,
                selected_chunks=chunks,
                remaining_chunks=chunks,
                existing_authoritative=0,
            )
        to_summarize = [c for c in chunks if c["chunk_id"] not in auth_hashes]
        if not to_summarize:
            return SummaryGenerationResult(
                chunks_attempted=len(chunks),
                summaries_written=0,
                authoritative_chunks=len(chunks),
                missing_chunk_ids=(),
                files_attempted=1,
                files_summarized=0,
            )
        active_chunks = to_summarize[:max_chunks] if max_chunks is not None else to_summarize
        existing_authoritative = len(chunks) - len(to_summarize)

        if not self._profile_allowed() or (
            not self.summarization_config.get("base_url") and not commercial_egress_allowed()
        ):
            return self._blocked_call_result(
                reason="disabled_by_profile" if self.switched_off() else "deployment_policy",
                file_path=file_path,
                selected_chunks=active_chunks,
                remaining_chunks=to_summarize,
                existing_authoritative=existing_authoritative,
            )

        if _stop_requested(cancel_check):
            return SummaryGenerationResult(
                chunks_attempted=0,
                summaries_written=0,
                authoritative_chunks=existing_authoritative,
                missing_chunk_ids=tuple(chunk["chunk_id"] for chunk in to_summarize),
                files_attempted=1,
                files_summarized=0,
                remaining_chunks=len(to_summarize),
                scope_drained=False,
                cancelled=True,
            )

        def blocked(error: TimeoutError | None = None) -> SummaryGenerationResult:
            busy = isinstance(error, _ProbeBusy)
            return self._blocked_call_result(
                reason="probe_busy" if busy else "timeout",
                file_path=file_path,
                selected_chunks=active_chunks,
                remaining_chunks=to_summarize,
                existing_authoritative=existing_authoritative,
                timeout_seconds=None if busy else call_timeout_seconds,
            )

        def expired() -> bool:
            return time.monotonic() >= deadline

        tally = _CALL_TALLY.get()
        assert tally is not None
        tally.deadline = deadline

        def stop_generation() -> bool:
            return tally.revoked or expired() or send_check() or expired()

        tally.batch_send_check = stop_generation
        local: tuple[LocalDescription, ...] = ()
        reused: dict[str, Prior] = {}
        evidence: dict[str, Evidence] = {}
        enabled = mode is not settings.DecisionMode.OFF and self.can_summarize()
        if enabled and not settings.summary_decisions_enabled(mode):
            tally.work.fallback("denied", len(active_chunks))
            enabled = False
        if active_chunks and (persist and self.summarization_config.get("base_url") or enabled):
            with sqlite3.connect(self.db_path) as conn:
                evidence = verified_evidence(conn, file_id, file_path, file_content, active_chunks)
        prior_rows, self.predecessor = self.predecessor, None
        candidates: dict[str, Prior] = {}
        if (
            enabled
            and persist
            and prior_rows
            and prior_rows.path == file_path
            and evidence
            and settings.summary_decisions_enabled(mode)
            and not stop_generation()
        ):
            try:
                resolution = await self._profile_resolution(stop_generation)
            except _ProbeTimeout as exc:
                return blocked(exc)
            if (
                resolution
                and resolution.models_probe_verified
                and resolution.effective_model in resolution.available_models
            ):
                candidates = prior_rows.eligible(
                    evidence,
                    self.summarization_config.get("profile_id"),
                    self._prompt_fingerprint(),
                    resolution.effective_model,
                )
        if enabled and persist and prior_rows and not candidates:
            tally.work.fallback("unverified_prior", len(active_chunks))
        if enabled and (not persist or candidates):
            local, reused = await partition(
                mode=mode,
                chunks=active_chunks,
                source=file_content,
                evidence=evidence,
                work=tally.work,
                deadline=deadline,
                cancel_check=stop_generation,
                stop_reason=guard.stop_reason,
                fixture=self.decision_fixture,
                priors=candidates if persist else None,
            )
        resolved = {d.chunk_id for d in local} | reused.keys()
        unresolved = [c for c in active_chunks if c["chunk_id"] not in resolved]
        summaries = ()
        if unresolved and not stop_generation():
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                call = self._generate(
                    file_id,
                    file_path,
                    file_content,
                    unresolved,
                    symbol_map,
                    stop_generation,
                )
                response = await self._await_summary_call_with_timeout(
                    call, timeout_seconds=remaining
                )
                summaries = _accepted_summaries(response, unresolved)
                tally.work.generated_targets += len(summaries)
            except TimeoutError as exc:
                return blocked(exc)

        if expired():
            return blocked()
        if guard.stale():
            return self._blocked_call_result(
                reason=guard.stop_reason(),
                file_path=file_path,
                selected_chunks=active_chunks,
                remaining_chunks=to_summarize,
                existing_authoritative=existing_authoritative,
            )
        merged = {s.chunk_id: s for s in summaries}
        merged.update(
            {
                cid: GeneratedSummary(
                    cid, row.summary, row.audit["provider_name"], row.audit["llm_model"], "reuse"
                )
                for cid, row in reused.items()
            }
        )
        summaries = tuple(merged[c["chunk_id"]] for c in active_chunks if c["chunk_id"] in merged)
        summarized_chunk_ids: set[str] = set()
        if persist and summaries:
            try:
                summarized_chunk_ids = self._store_batch(
                    file_id,
                    file_path,
                    file_content,
                    active_chunks,
                    symbol_map,
                    summaries,
                    reused,
                    evidence,
                    tally,
                    cancel_check,
                    guard,
                    expired,
                )
            except TimeoutError:
                return blocked()
            except sqlite3.Error:
                tally.work.fallback("storage_error", len(summaries))
                return self._blocked_call_result(
                    reason="storage_error",
                    file_path=file_path,
                    selected_chunks=active_chunks,
                    remaining_chunks=to_summarize,
                    existing_authoritative=existing_authoritative,
                )
        # A concurrent winner can disappear while other targets are being recovered.
        summarized_chunk_ids.update(
            cid for cid in tally.concurrent if self._authoritative_text(cid) is not None
        )
        missing_chunk_ids = [
            c["chunk_id"] for c in to_summarize if c["chunk_id"] not in summarized_chunk_ids
        ]
        return SummaryGenerationResult(
            chunks_attempted=len(active_chunks),
            summaries_written=tally.committed,
            authoritative_chunks=existing_authoritative + len(summarized_chunk_ids),
            missing_chunk_ids=tuple(missing_chunk_ids),
            files_attempted=1,
            files_summarized=int(bool(tally.committed)),
            remaining_chunks=len(missing_chunk_ids),
            scope_drained=len(missing_chunk_ids) == 0,
            summaries=() if tally.fenced or tally.busy else summaries,
            cancelled=_stop_requested(cancel_check),
            local_descriptions=local,
        )

    def _store_batch(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        chunks: list[dict],
        symbol_map: dict[int, str],
        summaries: tuple[GeneratedSummary, ...],
        reused: dict[str, Prior],
        evidence: dict[str, Evidence],
        tally: _WriteTally,
        cancel_check: Callable[[], bool] | None,
        guard: _SummaryGuard,
        expired: Callable[[], bool],
    ) -> set[str]:
        resolution = self._profile_model_resolution
        audits = {}
        for item in summaries:
            if item.chunk_id in reused:
                continue
            provider = item.provider_name or (
                "openai_compatible" if self.summarization_config.get("base_url") else "unknown"
            )
            model = item.llm_model
            if provider == "openai_compatible" and not model:
                model = (
                    resolution.effective_model
                    if resolution
                    else self.summarization_config.get("model_name")
                )
            audits[item.chunk_id] = self._build_summary_audit_metadata(
                model_name=model or "unknown", provider_name=provider, origin=item.origin
            )
        lookup = {c["chunk_id"]: c for c in chunks}
        completed: set[str] = set()
        stored: set[str] = set()
        models: set[str] = set()

        def stopped() -> bool:
            # Soft prefill interrupts may finish the current send. A deadline
            # or lost generation always revokes the transaction.
            draining = self.finish_in_flight or (self.finish_started_transaction and bool(stored))
            if guard.stale() or (not draining and _stop_requested(cancel_check)):
                return True
            if expired():
                raise TimeoutError
            return False

        with self._fenced_write() as allowed:
            if not allowed or stopped():
                return completed
            with self._get_sqlite_store()._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if stopped():
                    return set()
                if (
                    evidence
                    and verified_evidence(conn, file_id, file_path, file_content, chunks)
                    != evidence
                ):
                    tally.work.fallback("stale_snapshot", len(summaries))
                    return completed
                for summary in summaries:
                    cid = summary.chunk_id
                    c = lookup[cid]
                    if conn.execute(
                        "SELECT 1 FROM chunk_summaries WHERE chunk_hash=? AND is_authoritative=1 "
                        "AND profile_id IS ? AND prompt_fingerprint=?",
                        (
                            cid,
                            self.summarization_config.get("profile_id"),
                            self._prompt_fingerprint(),
                        ),
                    ).fetchone():
                        completed.add(cid)
                        continue
                    if cid in reused:
                        prior = reused[cid]
                        metadata = prior.audit.copy()
                        metadata["reuse"] = {
                            "revision": "cosmetic-v1",
                            "predecessor_digest": prior.digest,
                        }
                    else:
                        metadata = audits[cid]
                    if cid in evidence and (
                        cid in reused
                        or (
                            summary.origin == "profile_batch"
                            and resolution
                            and resolution.models_probe_verified
                            and summary.llm_model == resolution.effective_model
                            and summary.llm_model in resolution.available_models
                        )
                    ):
                        metadata["summary_evidence"] = evidence[cid].audit(
                            summary.summary, metadata
                        )
                    if stopped():
                        conn.rollback()
                        return set()
                    if self._persist_summary(
                        chunk_hash=cid,
                        file_id=file_id,
                        chunk_start=c.get("line_start") or 1,
                        chunk_end=c.get("line_end") or 1,
                        symbol=_symbol_name(symbol_map, c),
                        summary_text=summary.summary,
                        model_name=metadata["llm_model"],
                        is_authoritative=True,
                        audit_metadata=metadata,
                    ):
                        stored.add(cid)
                        models.add(metadata["llm_model"])
                if stopped():
                    conn.rollback()
                    return set()
        # A rolled back transaction contributes nothing to either tally.
        if len(models) == 1:
            model = next(iter(models))
            if isinstance(model, str) and model.strip() and model != "unknown":
                tally.committed_model = model
        tally.committed += len(stored)
        self.committed_writes += len(stored)
        tally.work.reused_targets += len(stored & reused.keys())
        return completed | stored

    async def _generate(
        self,
        file_id: int,
        file_path: str,
        file_content: str,
        active_chunks: List[Dict],
        symbol_map: Dict[int, str],
        cancel_check: Optional[Callable[[], bool]],
    ) -> Tuple[GeneratedSummary, ...]:
        try:
            if _stop_requested(cancel_check):
                return ()
            summary_call: Any
            if self.summarization_config.get("base_url"):
                summary_call = self._call_profile_batch_api(
                    file_id,
                    file_path,
                    file_content,
                    active_chunks,
                    symbol_map,
                    **_stop_kwargs(cancel_check),
                )
            else:
                summary_call = self._call_batch_api(
                    file_id, file_path, file_content, active_chunks, symbol_map
                )
            return _normalize_generated_summaries(await summary_call)
        except TimeoutError:
            raise
        except Exception as exc:
            large = isinstance(exc, FileTooLargeError)
            return await self._recover_with_profile_or_topological(
                file_id=file_id,
                file_path=file_path,
                file_content=file_content,
                chunks=active_chunks,
                symbol_map=symbol_map,
                warning_prefix="Large-file fallback" if large else "Batch API failed",
                error=exc,
                retry_profile_batch=large or not self.summarization_config.get("base_url"),
                cancel_check=cancel_check,
            )


class ComprehensiveChunkWriter(FileBatchSummarizer):
    """Summarizes all un-summarized chunks in the index.

    Chunks are grouped by file so each file's content is read from disk only
    once.  Each file's chunks are handed off to ``FileBatchSummarizer``, which
    sends a single API call per file (or falls back to the topological
    per-chunk path for very large files).

    Requires either an active MCP session with sampling capability **or** an
    ``ANTHROPIC_API_KEY`` / ``OPENAI_API_KEY`` / ``CEREBRAS_API_KEY``
    environment variable.
    """

    def _fetch_unsummarized_rows(
        self, *, limit: int, target_paths: Optional[Sequence[Path]] = None
    ) -> List[Any]:
        normalized_paths = {
            Path(path).resolve(strict=False).as_posix() for path in (target_paths or []) if path
        }
        with sqlite3.connect(self.db_path) as conn:
            # Fail closed on scheme-dependent reads (CHUNKERSAFE Lane A).
            assert_chunk_scheme_readable(conn)
            where_clauses = ["(cs.chunk_hash IS NULL OR cs.is_authoritative IS NOT 1)"]
            params: list[Any] = []
            if profile_id := self.summarization_config.get("profile_id"):
                where_clauses = [
                    "(cs.chunk_hash IS NULL OR cs.is_authoritative IS NOT 1 "
                    "OR cs.profile_id IS NOT ? OR cs.prompt_fingerprint IS NOT ?)"
                ]
                params.extend((profile_id, self._prompt_fingerprint()))
            if normalized_paths:
                placeholders = ", ".join("?" for _ in normalized_paths)
                where_clauses.append(f"f.path IN ({placeholders})")
                params.extend(sorted(normalized_paths))
            params.append(limit)
            cursor = conn.execute(
                f"""SELECT c.chunk_id, c.file_id, c.line_start, c.line_end,
                           c.content, c.node_type, c.parent_chunk_id,
                           c.language, s.name AS symbol, f.path AS file_path,
                           c.symbol_id
                    FROM code_chunks c
                    JOIN files f ON c.file_id = f.id
                    LEFT JOIN symbols s ON c.symbol_id = s.id
                    LEFT JOIN chunk_summaries cs ON c.chunk_id = cs.chunk_hash
                    WHERE {SOURCE_CHUNKS} AND {" AND ".join(where_clauses)}
                    ORDER BY f.path, c.line_start, c.line_end, c.chunk_id
                    LIMIT ?""",
                tuple(params),
            )
            rows = cursor.fetchall()
        return rows

    def _count_unsummarized_rows(self, *, target_paths: Optional[Sequence[Path]] = None) -> int:
        normalized_paths = {
            Path(path).resolve(strict=False).as_posix() for path in (target_paths or []) if path
        }
        with sqlite3.connect(self.db_path) as conn:
            # Fail closed on scheme-dependent reads (CHUNKERSAFE Lane A).
            assert_chunk_scheme_readable(conn)
            where_clauses = ["(cs.chunk_hash IS NULL OR cs.is_authoritative IS NOT 1)"]
            params: list[Any] = []
            if profile_id := self.summarization_config.get("profile_id"):
                where_clauses = [
                    "(cs.chunk_hash IS NULL OR cs.is_authoritative IS NOT 1 "
                    "OR cs.profile_id IS NOT ? OR cs.prompt_fingerprint IS NOT ?)"
                ]
                params.extend((profile_id, self._prompt_fingerprint()))
            if normalized_paths:
                placeholders = ", ".join("?" for _ in normalized_paths)
                where_clauses.append(f"f.path IN ({placeholders})")
                params.extend(sorted(normalized_paths))
            cursor = conn.execute(
                f"""SELECT COUNT(*)
                    FROM code_chunks c
                    JOIN files f ON c.file_id = f.id
                    LEFT JOIN chunk_summaries cs ON c.chunk_id = cs.chunk_hash
                    WHERE {SOURCE_CHUNKS} AND {" AND ".join(where_clauses)}""",
                tuple(params),
            )
            row = cursor.fetchone()
        return int(row[0]) if row else 0

    def _process_scope_chunk_limit_for_language(
        self, language: str, limit: int, *, repo_scope: bool = False
    ) -> int:
        normalized_language = (language or "").lower()
        if normalized_language in _DOC_CONTEXT_LANGUAGES:
            if repo_scope:
                return min(limit, _REPO_SCOPE_DOC_PROCESS_SCOPE_CHUNK_LIMIT)
            return min(limit, _DOC_PROCESS_SCOPE_CHUNK_LIMIT)
        return limit

    def _file_chunk_window_for_language(
        self, language: str, *, repo_scope: bool = False
    ) -> Optional[int]:
        normalized_language = (language or "").lower()
        if repo_scope and normalized_language in _DOC_CONTEXT_LANGUAGES:
            return _REPO_SCOPE_DOC_FILE_CHUNK_WINDOW
        return None

    def _read_scope_file_content(self, file_path: str) -> str:
        """Return the file text given to the summarizer as context for its chunks.

        The default reads the checkout. A caller summarizing a published index
        outside a staged build overrides this to read the published commit.
        """
        try:
            with open(file_path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        except Exception:
            return ""

    async def process_scope(
        self,
        *,
        limit: int = 500,
        target_paths: Optional[Sequence[Path]] = None,
        max_batches: Optional[int] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        deadline: float | None = None,
    ) -> SummaryGenerationResult:
        """Generate summaries for unsummarized chunks within an optional file scope."""
        if not self.can_summarize():
            logger.warning(
                "Cannot run summarization: %s",
                self.refusal()
                or "no MCP sampling and no API key set "
                "(set CEREBRAS_API_KEY, ANTHROPIC_API_KEY, or OPENAI_API_KEY)",
            )
            remaining = self._count_unsummarized_rows(target_paths=target_paths)
            return SummaryGenerationResult(
                remaining_chunks=remaining,
                scope_drained=not remaining,
                blocked_call_reason=(
                    None
                    if not remaining
                    else "disabled_by_profile" if self.switched_off() else "unavailable"
                ),
            )

        work = SummaryWork()
        total_committed = 0
        committed_model = None
        total_attempted = 0
        total_summaries_written = 0
        total_authoritative_chunks = 0
        total_files_attempted = 0
        total_files_summarized = 0
        missing_chunk_ids: List[str] = []
        remaining_chunks = 0

        incomplete_attempt = False
        batches_processed = 0
        repo_scope = len(target_paths or []) > 1
        call_timeout_seconds = self._repo_scope_call_timeout_seconds() if repo_scope else None
        while True:
            if cancel_check is not None and cancel_check():
                remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                return SummaryGenerationResult(
                    chunks_attempted=total_attempted,
                    summaries_written=total_summaries_written,
                    summaries_committed=total_committed,
                    committed_model=committed_model,
                    work=work,
                    authoritative_chunks=total_authoritative_chunks,
                    missing_chunk_ids=tuple(missing_chunk_ids),
                    files_attempted=total_files_attempted,
                    files_summarized=total_files_summarized,
                    batches_processed=batches_processed,
                    remaining_chunks=remaining_chunks,
                    scope_drained=False,
                    cancelled=True,
                )
            rows = self._fetch_unsummarized_rows(limit=limit, target_paths=target_paths)
            if not rows:
                if total_attempted == 0:
                    logger.info("ComprehensiveChunkWriter: no unsummarized chunks found")
                remaining_chunks = 0
                break

            # Group chunks and symbol names by file_id.
            file_meta: Dict[int, tuple] = {}  # file_id -> (file_path, language)
            file_chunks: Dict[int, List[Dict]] = {}
            file_symbol_maps: Dict[int, Dict[int, str]] = {}
            max_files = _REPO_SCOPE_FILE_LIMIT if repo_scope else None

            for row in rows:
                (
                    chunk_id,
                    file_id,
                    line_start,
                    line_end,
                    chunk_content,
                    node_type,
                    parent_chunk_id,
                    language,
                    symbol,
                    file_path,
                    symbol_id,
                ) = row

                if file_id not in file_meta:
                    if max_files is not None and len(file_meta) >= max_files:
                        continue
                    file_meta[file_id] = (file_path, language or "unknown")
                    file_chunks[file_id] = []
                    file_symbol_maps[file_id] = {}

                chunk_cap = self._process_scope_chunk_limit_for_language(
                    language or "unknown",
                    limit,
                    repo_scope=repo_scope,
                )
                if len(file_chunks[file_id]) < chunk_cap:
                    file_chunks[file_id].append(
                        {
                            "chunk_id": chunk_id,
                            "file_id": file_id,
                            "line_start": line_start,
                            "line_end": line_end,
                            "content": chunk_content,
                            "node_type": node_type,
                            "parent_chunk_id": parent_chunk_id,
                            "language": language,
                            "symbol_id": symbol_id,
                        }
                    )
                if symbol_id and symbol:
                    file_symbol_maps[file_id][symbol_id] = symbol

            selected_chunk_count = sum(len(chunks) for chunks in file_chunks.values())
            if selected_chunk_count == 0:
                remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                break

            pass_summaries_written = 0

            for file_id, (file_path, _) in file_meta.items():
                if cancel_check is not None and cancel_check():
                    remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                    return SummaryGenerationResult(
                        chunks_attempted=total_attempted,
                        summaries_written=total_summaries_written,
                        summaries_committed=total_committed,
                        committed_model=committed_model,
                        work=work,
                        authoritative_chunks=total_authoritative_chunks,
                        missing_chunk_ids=tuple(missing_chunk_ids),
                        files_attempted=total_files_attempted,
                        files_summarized=total_files_summarized,
                        batches_processed=batches_processed,
                        remaining_chunks=remaining_chunks,
                        scope_drained=False,
                        cancelled=True,
                    )
                file_language = (
                    (file_meta[file_id][1] or "unknown") if file_id in file_meta else "unknown"
                )
                file_chunk_window = self._file_chunk_window_for_language(
                    file_language,
                    repo_scope=repo_scope,
                )
                file_content = self._read_scope_file_content(file_path)
                total_attempted += len(file_chunks[file_id])
                total_files_attempted += 1

                try:
                    file_result = await self.summarize_file_chunks(
                        file_id=file_id,
                        file_path=file_path,
                        file_content=file_content,
                        chunks=file_chunks[file_id],
                        symbol_map=file_symbol_maps[file_id],
                        persist=True,
                        max_chunks=file_chunk_window,
                        call_timeout_seconds=call_timeout_seconds,
                        deadline=deadline,
                        cancel_check=cancel_check,
                    )
                    work.add(getattr(file_result, "work", SummaryWork()))
                    pass_summaries_written += file_result.summaries_written
                    total_summaries_written += file_result.summaries_written
                    committed_model = merge_committed_model(
                        committed_model, total_committed, file_result
                    )
                    total_committed += file_result.summaries_committed
                    total_authoritative_chunks += file_result.authoritative_chunks
                    total_files_summarized += file_result.files_summarized
                    # In drain mode a partially successful file may resume only
                    # the unresolved tail. Forget missing IDs completed this pass.
                    selected = {c["chunk_id"] for c in file_chunks[file_id]}
                    missing_chunk_ids = [cid for cid in missing_chunk_ids if cid not in selected]
                    missing_chunk_ids.extend(file_result.missing_chunk_ids)
                    if max_batches is not None or not file_result.summaries_written:
                        # Unattempted document windows are still eligible.
                        attempted = file_chunks[file_id][:file_chunk_window]
                        incomplete_attempt |= any(
                            c["chunk_id"] in file_result.missing_chunk_ids for c in attempted
                        )
                    if file_result.write_fenced or file_result.write_busy:
                        # A staged rebuild fenced the target generation, or
                        # another writer holds the lock: stop rather than spend
                        # provider calls on work that cannot be stored now.
                        remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                        return SummaryGenerationResult(
                            chunks_attempted=total_attempted,
                            summaries_written=total_summaries_written,
                            summaries_committed=total_committed,
                            committed_model=committed_model,
                            work=work,
                            authoritative_chunks=total_authoritative_chunks,
                            missing_chunk_ids=tuple(missing_chunk_ids),
                            files_attempted=total_files_attempted,
                            files_summarized=total_files_summarized,
                            batches_processed=batches_processed,
                            remaining_chunks=remaining_chunks,
                            scope_drained=False,
                            write_fenced=file_result.write_fenced,
                            write_busy=file_result.write_busy,
                        )
                    if file_result.blocked_call_reason is not None:
                        remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                        return SummaryGenerationResult(
                            chunks_attempted=total_attempted,
                            summaries_written=total_summaries_written,
                            summaries_committed=total_committed,
                            committed_model=committed_model,
                            work=work,
                            authoritative_chunks=total_authoritative_chunks,
                            missing_chunk_ids=tuple(missing_chunk_ids),
                            files_attempted=total_files_attempted,
                            files_summarized=total_files_summarized,
                            batches_processed=batches_processed,
                            remaining_chunks=remaining_chunks,
                            scope_drained=False,
                            blocked_call_reason=file_result.blocked_call_reason,
                            blocked_call_file_path=file_result.blocked_call_file_path,
                            blocked_call_chunk_ids=file_result.blocked_call_chunk_ids,
                            blocked_call_timeout_seconds=file_result.blocked_call_timeout_seconds,
                        )
                except Exception as exc:
                    incomplete_attempt = True
                    logger.error("Failed to summarize file (%s)", type(exc).__name__)
                    missing_chunk_ids.extend(
                        [chunk["chunk_id"] for chunk in file_chunks.get(file_id, [])]
                    )

            if _stop_requested(cancel_check):
                remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                break
            if pass_summaries_written == 0:
                remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
                logger.info(
                    "ComprehensiveChunkWriter: made no progress on %d remaining chunks",
                    len(rows),
                )
                break
            batches_processed += 1
            remaining_chunks = self._count_unsummarized_rows(target_paths=target_paths)
            if incomplete_attempt or (max_batches is not None and batches_processed >= max_batches):
                break

        logger.info(
            "ComprehensiveChunkWriter: stored %d/%d summaries",
            total_summaries_written,
            total_attempted,
        )
        return SummaryGenerationResult(
            chunks_attempted=total_attempted,
            summaries_written=total_summaries_written,
            summaries_committed=total_committed,
            committed_model=committed_model,
            work=work,
            authoritative_chunks=total_authoritative_chunks,
            missing_chunk_ids=tuple(missing_chunk_ids),
            files_attempted=total_files_attempted,
            files_summarized=total_files_summarized,
            batches_processed=batches_processed,
            remaining_chunks=remaining_chunks,
            scope_drained=remaining_chunks == 0,
            cancelled=_stop_requested(cancel_check),
            blocked_call_reason="incomplete_attempt" if incomplete_attempt else None,
        )

    async def process_all(self, limit: int = 500) -> int:
        """Generate summaries for every unsummarized chunk, grouped by file."""
        result = await self.process_scope(limit=limit)
        return result.summaries_written


# Reserve before launch. Every active lazy generation could outlive its worker,
# including across restarts and writers running on different event loops.
_MAX_LAZY_GENERATIONS = 2
_LAZY_GENERATIONS: set[asyncio.Task[GeneratedSummary | None]] = set()
_LAZY_GENERATIONS_LOCK = threading.Lock()


def _retire_lazy_generation(task: asyncio.Task[GeneratedSummary | None]) -> None:
    with _LAZY_GENERATIONS_LOCK:
        _LAZY_GENERATIONS.discard(task)
    if not task.cancelled():
        task.exception()  # Observe failures even if cancellation raced completion.


class LazyChunkWriter(ChunkWriter):
    """Enqueues chunks seen during search and summarizes them in the background.

    Usage::

        writer = LazyChunkWriter(db_path=..., qdrant_client=None)
        writer.start()                      # launch background worker
        writer.update_session(session)      # call on every tool invocation
        writer.enqueue(chunk_data_dict)     # fire-and-forget after each search
    """

    def __init__(
        self,
        db_path: str,
        qdrant_client: Any,
        session: Any = None,
        client_name: Optional[str] = None,
        summarization_config: Optional[Dict[str, Any]] = None,
        decision_fixture: SummaryFixture | None = None,
    ):
        super().__init__(
            db_path,
            qdrant_client,
            session,
            client_name,
            summarization_config,
            decision_fixture=decision_fixture,
        )
        self.work = SummaryWork()
        self.queue: asyncio.Queue = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._in_flight: Any = None
        self._stopped = False

    def start(self) -> None:
        """Start the background worker task (idempotent)."""
        if self._task is None:
            self._stopped = False
            # Publish the worker identity before it can launch a provider.
            self._task = asyncio.create_task(self._worker(), eager_start=False)

    async def stop(self) -> None:
        """Cancel and await the owned background task before closing its storage.

        Queued and in-flight (including backing-off) entries are dropped; one
        line records how many, so a shutdown that loses lazy work is visible.
        """
        task = self._task
        dropped = self.queue.qsize() + int(self._in_flight is not None)
        if not self._stopped:
            # Revoke authority before cancellation. A provider may catch it
            # and return a perfectly valid answer. Keep start() idempotent
            # until the old worker has relinquished the queue and store.
            self._stopped = True
            if task is not None:
                task.cancel()
        if task is not None:
            # Only provider children can outlive shutdown. Always join the
            # worker through storage cleanup and its one task_done() per item.
            await asyncio.gather(task, return_exceptions=True)
            if self._task is not task:
                return  # A concurrent stop already settled this worker.
            self._task = None
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        self._in_flight = None
        logger.info("Lazy summary writer stopped; %d pending entries dropped", dropped)
        if self._sqlite_store is not None:
            self._sqlite_store.close()
            self._sqlite_store = None

    def update_session(self, session: Any) -> None:
        """Refresh the MCP session reference used for sampling.

        Call this on every tool invocation so the writer always holds a live
        session even if the client reconnects.
        """
        self.session = session

    async def _worker(self) -> None:
        while not self._stopped:
            item = await self.queue.get()
            self._in_flight = item
            try:
                if isinstance(item, _QueuedSummary):
                    delay = item.not_before - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                if not self._stopped:
                    await self._summarize_queued(item)
            except Exception as exc:
                logger.error("Error summarizing chunk (%s)", type(exc).__name__)
            finally:
                self.queue.task_done()
                self._in_flight = None

    async def _generate_chunk(self, *args: Any, **kwargs: Any) -> GeneratedSummary | None:
        """Isolate only provider work. The worker still owns all storage and retries."""
        if asyncio.current_task() is not self._task:
            return await super()._generate_chunk(*args, **kwargs)

        tally = _CALL_TALLY.get()
        assert tally is not None  # _summarize_queued owns one tally per entry.
        with _LAZY_GENERATIONS_LOCK:
            if len(_LAZY_GENERATIONS) >= _MAX_LAZY_GENERATIONS:
                tally.work.fallback("lazy_generation_busy", 1)
                return None
            task = asyncio.create_task(super()._generate_chunk(*args, **kwargs), eager_start=False)
            _LAZY_GENERATIONS.add(task)
            task.add_done_callback(_retire_lazy_generation)

        try:
            # Cancelling a direct await would join the provider's cancellation
            # handler. wait() lets the worker settle this entry independently.
            await asyncio.wait({task})
            return task.result()
        finally:
            if not task.done():
                tally.revoked = True
                task.cancel()

    async def _summarize_queued(self, item: Any) -> Optional[str]:
        """Summarize one queued entry against the generation it was found in (#145).

        An entry carries the write fence of its generation. It is dropped when
        a staged rebuild has fenced or replaced that generation (before the
        provider call, or at the write). When another writer only holds the
        lock, it is requeued with backoff, up to ``MAX_BUSY_RETRIES`` times.
        """
        if self._stopped:
            return None
        if isinstance(item, _QueuedSummary):
            entry = item
        elif isinstance(item, tuple):
            entry = _QueuedSummary(chunk=item[0], fence=item[1])
        else:
            entry = _QueuedSummary(chunk=item, fence=None)
        # The entry's own tally covers its preflight fence too, so a worker that
        # inherited an active context (or a nested call) never records this
        # entry's BUSY/FENCED outcome into an unrelated caller's tally.
        with _call_tally() as tally:
            if entry.identity and entry.identity != _database_identity(self.db_path):
                self._record_refusal(WriteGate.FENCED)
                return None
            if entry.fence is not None:
                with self._fenced_write(entry.fence) as gate:
                    pass
                if gate is WriteGate.FENCED:
                    logger.info("Queued chunk summary dropped: its generation is being rebuilt")
                    return None
                if gate is WriteGate.BUSY:
                    self._requeue_busy(entry)
                    return None
            # Search has never been a live writer. Draining its store-shaped
            # entries must not activate a new provider or persistence path.
            search_hit = "metadata" in entry.chunk
            if search_hit and self.decision_fixture is None:
                self.work.fallback("search_warmup_disabled", 1)
                return None
            if not search_hit and entry.pending is None:
                # Avoid a decision when generation is already saturated. Recheck
                # at launch since another writer can take the slot meanwhile.
                with _LAZY_GENERATIONS_LOCK:
                    if len(_LAZY_GENERATIONS) >= _MAX_LAZY_GENERATIONS:
                        self.work.fallback("lazy_generation_busy", 1)
                        return None
            chunk = entry.chunk
            try:
                with sqlite3.connect(self.db_path) as conn:
                    assert_chunk_scheme_readable(conn)
                    row = conn.execute(
                        "SELECT language, content, line_start, line_end FROM code_chunks "
                        "WHERE file_id=? AND chunk_id=?",
                        (chunk["file_id"], chunk["chunk_hash"]),
                    ).fetchone()
                if not row or row[1:] != (
                    chunk["content"],
                    chunk["chunk_start"],
                    chunk["chunk_end"],
                ):
                    return None
                summary = await self.summarize_chunk(
                    chunk_hash=chunk["chunk_hash"],
                    file_id=chunk["file_id"],
                    chunk_start=chunk["chunk_start"],
                    chunk_end=chunk["chunk_end"],
                    symbol=chunk["symbol"],
                    content=chunk["content"],
                    language=row[0] or "unknown",
                    write_fence=entry.fence,
                    # start() clears _stopped. Revocation belongs to this entry
                    # so late provider failures can never resume fallback.
                    cancel_check=lambda: tally.revoked or self._stopped,
                    pending=entry.pending,
                    decision_only=search_hit,
                    decision_done=entry.decision_done,
                    admitted_identity=entry.identity,
                )
            finally:
                self.work.add(tally.work)
        if summary is None and tally.busy and not self._stopped:
            self._requeue_busy(
                replace(
                    entry,
                    pending=tally.pending or entry.pending,
                    decision_done=entry.decision_done or tally.decision_done,
                )
            )
        return summary

    #: Requeues of one lazy entry while another writer holds the lock.
    MAX_BUSY_RETRIES = 5
    #: Backoff seconds for the first busy retry; doubles per retry, capped.
    BUSY_RETRY_BASE_SECONDS = 2.0
    BUSY_RETRY_MAX_SECONDS = 60.0

    def _requeue_busy(self, entry: "_QueuedSummary") -> None:
        if self._stopped:
            return
        if entry.attempts >= self.MAX_BUSY_RETRIES:
            logger.warning(
                "Queued chunk summary dropped after %d retries: the index writer stayed busy",
                entry.attempts,
            )
            return
        delay = min(self.BUSY_RETRY_MAX_SECONDS, self.BUSY_RETRY_BASE_SECONDS * (2**entry.attempts))
        self.queue.put_nowait(
            replace(
                entry,
                attempts=entry.attempts + 1,
                not_before=time.monotonic() + delay,
            )
        )

    def enqueue(
        self,
        chunk_data: Dict[str, Any],
        write_fence: Optional[Callable[[], ContextManager[Any]]] = None,
    ) -> None:
        """Add a chunk to the background summarization queue (non-blocking).

        ``write_fence`` binds the entry to the generation it was found in, so a
        staged rebuild that begins before it is stored drops it, and a busy
        writer delays it (#145).
        """

        if self._stopped:
            return
        identity = None
        if "metadata" not in chunk_data or self.decision_fixture is not None:
            identity = _database_identity(self.db_path)
            if identity is None and settings.summary_decisions_enabled(
                settings.summary_decision_mode()
            ):
                self.fenced_writes += 1
                return
        self.queue.put_nowait(
            _QueuedSummary(chunk=dict(chunk_data), fence=write_fence, identity=identity)
        )


@dataclass(frozen=True)
class _QueuedSummary:
    """One lazy summary entry and the generation fence it was enqueued with."""

    chunk: Dict[str, Any]
    fence: Optional[Callable[[], ContextManager[Any]]]
    attempts: int = 0
    not_before: float = 0.0
    pending: GeneratedSummary | None = None
    decision_done: bool = False
    identity: tuple[int, int] | None = None
