"""Repo-owned MCP Tasks runtime for handshake-era STDIO connections.

The mcp 1.x SDK shipped an experimental Tasks runtime (SEP-1686):
``server.experimental.enable_tasks()``, ``ServerTaskContext`` and the default
``tasks/get``, ``tasks/result``, ``tasks/list`` and ``tasks/cancel`` handlers.
mcp 2.x removed that runtime when Tasks left the specification; only the
``Task*`` wire types remain in ``mcp.types``.

``reindex`` and ``write_summaries`` advertise ``execution.taskSupport =
"optional"`` and the README documents the task-augmented path, so this module
provides legacy task methods on every connection negotiated through the
``initialize`` handshake (protocol revisions 2024-11-05 through 2025-11-25),
as the v1 SDK did (Consiliency/Code-Index-MCP#124). The specification defines
Tasks only from 2025-11-25; the v1 SDK never gated them on the negotiated
version, and neither does this runtime:

- the ``tasks`` server capability is advertised in the ``initialize`` result;
- a task-augmented ``tools/call`` returns ``CreateTaskResult`` and runs the work
  in a background task group that lives as long as the server loop;
- the process handshake gates task status, result, listing and cancellation;
- public cancellation is terminal while result retrieval waits for worker exit.

Connections negotiated at 2026-07-28 or later have no Tasks in their schema:
the SDK strips ``execution`` from ``tools/list`` there, task metadata on a
``tools/call`` is ignored (the call runs synchronously) and ``tasks/*`` answer
``-32601`` (method not found).
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _distribution_version
from threading import Event
from typing import Any

import anyio
import anyio.abc
import mcp.types as types
from mcp.server import Server, ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp.types.methods import serialize_server_result
from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS

from mcp_server.storage.mcp_task_registry import MCPTaskRegistry, TaskCapacityError, is_terminal

#: mcp releases the Tasks runtime has been verified against. ``pyproject.toml``
#: pins the same window; re-test and widen both for each new mcp minor.
TESTED_MCP_RANGE = ">=2.2,<2.4"
_MIDDLEWARE_CONTRACT_HELP = (
    "index-it-mcp's Tasks runtime needs the mcp SDK's Server.middleware contract "
    f"(a list of (ctx, call_next) middleware), verified for mcp{TESTED_MCP_RANGE}. "
    f"Install a supported release, for example `pip install 'mcp{TESTED_MCP_RANGE}'`, "
    "or report the installed mcp version."
)

try:  # noqa: E402 - guarded so an unsupported mcp fails with an actionable message
    from mcp.server.context import CallNext, HandlerResult, ServerMiddleware
except ImportError as exc:  # pragma: no cover - only on an unsupported mcp
    raise ImportError(f"{_MIDDLEWARE_CONTRACT_HELP} ({exc})") from exc

logger = logging.getLogger(__name__)

MODEL_IMMEDIATE_RESPONSE_KEY = "io.modelcontextprotocol/model-immediate-response"
RELATED_TASK_METADATA_KEY = "io.modelcontextprotocol/related-task"

TaskWork = Callable[["TaskContext"], Awaitable[types.Result]]
SAFE_TASK_FAILURE = "The server could not complete the tool call."


class SafeTaskProtocolError(MCPError):
    """Explicitly public protocol error shared by dispatch and task settlement."""


def supports_tasks(protocol_version: str | None) -> bool:
    """Return whether the runtime serves Tasks on ``protocol_version``.

    True for every ``initialize``-handshake revision, as in the v1 SDK; the
    specification itself defines Tasks only from 2025-11-25.
    """
    return protocol_version in HANDSHAKE_PROTOCOL_VERSIONS


def _installed_mcp_version() -> str:
    try:
        return _distribution_version("mcp")
    except PackageNotFoundError:  # pragma: no cover - mcp is a hard dependency
        return "unknown"


def ensure_middleware_contract(server: Any) -> None:
    """Fail fast when the SDK's middleware contract is not the one verified.

    ``Server.middleware`` is marked provisional in mcp 2.x ("may change in a 2.x
    minor release"). The Tasks runtime appends one ``(ctx, call_next)``
    middleware to it, so check that shape before serving instead of failing on
    every request, or silently breaking task-augmented calls, after an mcp
    upgrade (Consiliency/Code-Index-MCP#132 review S1).
    """
    problems = []
    if not isinstance(getattr(server, "middleware", None), list):
        problems.append("Server.middleware is not a list")
    try:
        parameters = list(inspect.signature(ServerMiddleware.__call__).parameters)
    except TypeError, ValueError:
        parameters = []
    if parameters[1:] != ["ctx", "call_next"]:
        problems.append(
            f"ServerMiddleware.__call__ takes {parameters[1:]}, not ['ctx', 'call_next']"
        )
    if problems:
        raise RuntimeError(
            f"{_MIDDLEWARE_CONTRACT_HELP} Installed mcp {_installed_mcp_version()}: "
            + "; ".join(problems)
            + "."
        )


def tasks_capability() -> types.ServerTasksCapability:
    """The ``tasks`` capability the v1 SDK advertised once tasks were enabled."""
    return types.ServerTasksCapability(
        list=types.TasksListCapability(),
        cancel=types.TasksCancelCapability(),
        requests=types.ServerTasksRequestsCapability(
            tools=types.TasksToolsCapability(call=types.TasksCallCapability())
        ),
    )


def _tool_result_payload(result: types.Result, protocol_version: str) -> dict[str, Any]:
    """Wire form of a stored ``CallToolResult`` for the negotiated revision.

    A custom method's result skips the SDK's per-revision sieve, so apply the
    ``tools/call`` surface here; otherwise 2026-era fields such as
    ``resultType`` would leak onto a handshake-era wire.
    """
    dumped = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    return serialize_server_result("tools/call", protocol_version, dumped)


class TaskContext:
    """What task work sees; the subset of the v1 ``ServerTaskContext`` it used."""

    def __init__(
        self, task: types.Task, registry: MCPTaskRegistry, session: Any = None, *,
        owner: Event | None = None,
    ) -> None:
        self._task = task
        self._registry = registry
        self._session = session
        self._cancelled = False
        self._owner = owner
        self._outcome: types.Result | types.ErrorData | None = None

    @property
    def task_id(self) -> str:
        return self._task.task_id

    @property
    def task(self) -> types.Task:
        return self._task

    @property
    def is_cancelled(self) -> bool:
        return self._cancelled or (self._owner is not None and self._owner.is_set())

    def request_cancellation(self) -> None:
        self._cancelled = True

    async def update_status(self, message: str, *, notify: bool = True) -> None:
        await self.record_progress(message, {})
        if notify and not is_terminal(self._task.status):
            await self._send_notification()

    async def record_progress(self, message: str, progress: dict[str, Any]) -> None:
        self._task = await self._registry.record_progress(
            self.task_id, status_message=message, progress=progress, owner=self._owner
        )

    async def complete(self, result: types.Result) -> None:
        if self._outcome is None:
            self._outcome = result.model_copy(deep=True)

    async def fail(self, error: str) -> None:
        if self._outcome is None:
            self._outcome = types.ErrorData(code=types.INTERNAL_ERROR, message=SAFE_TASK_FAILURE)

    async def refresh(self) -> types.Task:
        """Re-read the task, which work may have finalized through the registry."""
        current = await self._registry.get_task(self.task_id)
        if current is not None:
            self._task = current
        return self._task

    async def _send_notification(self) -> None:
        if self._session is None:
            return
        task = self._task
        try:
            await self._session.send_notification(
                types.TaskStatusNotification(
                    params=types.TaskStatusNotificationParams(
                        task_id=task.task_id,
                        status=task.status,
                        status_message=task.status_message,
                        created_at=task.created_at,
                        last_updated_at=task.last_updated_at,
                        ttl=task.ttl,
                        poll_interval=task.poll_interval,
                    )
                )
            )
        except Exception as exc:  # status notifications are advisory
            logger.debug("task status notification not sent (%s)", type(exc).__name__)


class TaskCreated(Exception):
    """Carries a ``CreateTaskResult`` past the SDK's ``tools/call`` result check.

    The vendored 2025-11-25 result surface only accepts ``CallToolResult`` for
    ``tools/call``, although that protocol revision allows ``CreateTaskResult``.
    ``TaskRuntime.middleware`` turns this into the wire result.
    """

    def __init__(self, result: types.CreateTaskResult) -> None:
        super().__init__("task created")
        self.result = result


class TaskRequest:
    """Task view of one ``tools/call``; the duck type of the v1 ``Experimental``."""

    def __init__(
        self,
        metadata: types.TaskMetadata | None,
        runtime: TaskRuntime | None,
        session: Any = None,
    ) -> None:
        self.task_metadata = metadata
        self._runtime = runtime
        self._session = session

    @property
    def is_task(self) -> bool:
        return self.task_metadata is not None

    def validate_for_tool(self, tool: types.Tool) -> None:
        """Reject a call whose task mode the tool does not allow (-32601)."""
        mode = (tool.execution.task_support if tool.execution else None) or "forbidden"
        if mode == "required" and not self.is_task:
            raise SafeTaskProtocolError(
                types.METHOD_NOT_FOUND, "This tool requires task-augmented invocation"
            )
        if mode == "forbidden" and self.is_task:
            raise SafeTaskProtocolError(
                types.METHOD_NOT_FOUND, "This tool does not support task-augmented invocation"
            )

    async def run_task(
        self,
        work: TaskWork,
        *,
        task_id: str | None = None,
        model_immediate_response: str | None = None,
    ) -> types.CreateTaskResult:
        if self._runtime is None:
            raise RuntimeError("Task support not enabled.")
        if self.task_metadata is None:
            raise RuntimeError("Request is not task-augmented (no task field in params).")
        return await self._runtime.run_task(
            self.task_metadata,
            work,
            session=self._session,
            task_id=task_id,
            model_immediate_response=model_immediate_response,
        )


class TaskRuntime:
    """Background task group plus the ``tasks/*`` handlers for one server."""

    def __init__(
        self, registry: MCPTaskRegistry, *, authorize: Callable[[str], bool] | None = None
    ) -> None:
        self.registry = registry
        self.authorize = authorize
        self._task_group: anyio.abc.TaskGroup | None = None

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Own the task group background work runs in.

        As in the v1 SDK, leaving the context waits for in-flight task work
        rather than cancelling it: mutating work runs in worker threads that are
        never abandoned mid-write.
        """
        async with anyio.create_task_group() as tg:
            self._task_group = tg
            try:
                yield
            finally:
                self._task_group = None

    def request(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> TaskRequest:
        metadata = params.task if supports_tasks(ctx.protocol_version) else None
        return TaskRequest(metadata, self, ctx.session)

    async def run_task(
        self,
        metadata: types.TaskMetadata,
        work: TaskWork,
        *,
        session: Any = None,
        task_id: str | None = None,
        model_immediate_response: str | None = None,
    ) -> types.CreateTaskResult:
        if self._task_group is None:
            raise RuntimeError("Task runtime is not running.")
        owner = Event()
        try:
            task = await self.registry.create_task(metadata, task_id, owner=owner)
        except TaskCapacityError as exc:
            # MCPError passes through call_tool, so the client sees this
            # actionable message instead of "details": "ValueError" (#132 re-check R4).
            raise MCPError(types.INVALID_REQUEST, str(exc)) from exc
        task_ctx = TaskContext(task, self.registry, session, owner=owner)

        async def execute() -> None:
            outcome: types.Result | types.ErrorData = types.ErrorData(
                code=types.INTERNAL_ERROR, message=SAFE_TASK_FAILURE
            )
            try:
                result = await work(task_ctx)
                outcome = task_ctx._outcome or result
            except SafeTaskProtocolError as exc:
                outcome = exc.error
            except Exception as exc:
                logger.warning("Task worker failed (%s)", type(exc).__name__)
            finally:
                with anyio.CancelScope(shield=True):
                    settled = await self.registry.settle(task.task_id, owner, outcome)
                if settled is not None and settled.status != "cancelled":
                    task_ctx._task = settled
                    await task_ctx._send_notification()

        self._task_group.start_soon(execute)
        meta = (
            {MODEL_IMMEDIATE_RESPONSE_KEY: model_immediate_response}
            if model_immediate_response is not None
            else None
        )
        return types.CreateTaskResult(task=task, _meta=meta)

    def install(self, server: Server[Any]) -> None:
        """Register the ``tasks/*`` handlers and the task-result middleware."""
        server.add_request_handler("tasks/get", types.GetTaskRequestParams, self._get_task)
        server.add_request_handler(
            "tasks/result", types.GetTaskPayloadRequestParams, self._get_task_result
        )
        server.add_request_handler("tasks/list", types.PaginatedRequestParams, self._list_tasks)
        server.add_request_handler("tasks/cancel", types.CancelTaskRequestParams, self._cancel_task)
        ensure_middleware_contract(server)
        server.middleware.append(self.middleware)

    async def middleware(
        self, ctx: ServerRequestContext[Any], call_next: CallNext
    ) -> HandlerResult:
        try:
            return await call_next(ctx)
        except TaskCreated as created:
            return created.result.model_dump(by_alias=True, mode="json", exclude_none=True)

    def _require_tasks(self, ctx: ServerRequestContext[Any]) -> None:
        if not supports_tasks(ctx.protocol_version):
            raise MCPError(types.METHOD_NOT_FOUND, "Method not found", ctx.method)
        if self.authorize is not None and not self.authorize(ctx.method):
            raise MCPError(
                types.INVALID_REQUEST, "Handshake required", {"code": "handshake_required"}
            )

    async def _require_task(self, task_id: str) -> types.Task:
        task = await self.registry.get_task(task_id)
        if task is None:
            raise MCPError(types.INVALID_PARAMS, f"Task not found: {task_id}")
        return task

    async def _get_task(
        self, ctx: ServerRequestContext[Any], params: types.GetTaskRequestParams
    ) -> types.GetTaskResult:
        self._require_tasks(ctx)
        task = await self._require_task(params.task_id)
        return types.GetTaskResult(**task.model_dump())

    async def _get_task_result(
        self, ctx: ServerRequestContext[Any], params: types.GetTaskPayloadRequestParams
    ) -> dict[str, Any]:
        """Block until the task is terminal, then return its stored payload.

        Returned as a wire dict: mcp 2.x models drop unknown fields, and the
        payload is a full ``CallToolResult`` carried by ``GetTaskPayloadResult``.
        """
        self._require_tasks(ctx)
        task_id = params.task_id
        related = {
            RELATED_TASK_METADATA_KEY: types.RelatedTaskMetadata(task_id=task_id).model_dump(
                by_alias=True, mode="json", exclude_none=True
            )
        }
        try:
            async with self.registry.pin_result(task_id) as record:
                while record.finished_at is None:
                    await self.registry.wait_for_update(task_id)
                result = await self.registry.get_result(task_id)
        except ValueError as exc:
            raise MCPError(types.INVALID_PARAMS, "Task not found") from exc
        if isinstance(result, types.ErrorData):
            error = MCPError.from_error_data(result)
            error.error = result
            raise error
        if result is None:
            raise MCPError(types.INTERNAL_ERROR, SAFE_TASK_FAILURE)
        payload = _tool_result_payload(result, ctx.protocol_version)
        payload["_meta"] = {**(payload.get("_meta") or {}), **related}
        return payload

    async def _list_tasks(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams
    ) -> types.ListTasksResult:
        self._require_tasks(ctx)
        try:
            tasks, next_cursor = await self.registry.list_tasks(params.cursor)
        except ValueError as exc:
            raise MCPError(types.INVALID_PARAMS, "Invalid cursor") from exc
        return types.ListTasksResult(tasks=tasks, next_cursor=next_cursor)

    async def _cancel_task(
        self, ctx: ServerRequestContext[Any], params: types.CancelTaskRequestParams
    ) -> types.CancelTaskResult:
        """Request cooperative cancellation; work stops at its next safe point."""
        self._require_tasks(ctx)
        try:
            task = await self.registry.request_cancellation(
                params.task_id,
                status_message="Cancellation requested; waiting for a safe stop point.",
            )
        except ValueError as exc:
            task = await self.registry.get_task(params.task_id)
            message = (
                f"Cannot cancel task in terminal state '{task.status}'"
                if task is not None and is_terminal(task.status)
                else "Task not found"
            )
            raise MCPError(types.INVALID_PARAMS, message) from exc
        await TaskContext(task, self.registry, getattr(ctx, "session", None))._send_notification()
        return types.CancelTaskResult(**task.model_dump())
