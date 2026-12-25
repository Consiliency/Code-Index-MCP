"""Controlled legacy task schedules, independent of installed tool parity."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from mcp import types
from mcp.shared.exceptions import MCPError

from mcp_server.cli.task_runtime import TaskContext, TaskRuntime
from mcp_server.storage import mcp_task_registry as storage

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(15)]
FLOOR = 1_000
LONG_TTL = 5_000
CONNECTION = SimpleNamespace(protocol_version="2025-11-25")


class Clock(datetime):
    current = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz: timezone | None = None) -> datetime:
        if tz is None:
            return cls.current.replace(tzinfo=None)
        return cls.current.astimezone(tz)

    @classmethod
    def advance(cls, milliseconds: int) -> None:
        cls.current += timedelta(milliseconds=milliseconds)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> storage.MCPTaskRegistry:
    monkeypatch.setattr(Clock, "current", datetime(2026, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(storage, "datetime", Clock)
    return storage.MCPTaskRegistry(min_ttl_ms=FLOOR, max_ttl_ms=LONG_TTL, max_tasks=1)


def check_wire(original: types.Task, observed: types.Task) -> None:
    assert observed.ttl == original.ttl
    assert observed.created_at == original.created_at


async def successful_work(_context) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text="settled marker")])


async def retrieve(runtime: TaskRuntime, task_id: str) -> dict:
    return await runtime._get_task_result(
        CONNECTION, types.GetTaskPayloadRequestParams(task_id=task_id)
    )


async def cancel(runtime: TaskRuntime, task_id: str) -> types.CancelTaskResult:
    return await runtime._cancel_task(CONNECTION, types.CancelTaskRequestParams(task_id=task_id))


async def assert_full(registry: storage.MCPTaskRegistry) -> None:
    with pytest.raises(storage.TaskCapacityError, match="retry"):
        await registry.create_task(types.TaskMetadata(), "pressure")


@pytest.mark.parametrize("operation", ["eviction", "delete", "expiry"])
async def test_advertised_deadline_and_settlement_expiry(registry, operation: str) -> None:
    runtime = TaskRuntime(registry)

    async def complete(context) -> types.CallToolResult:
        Clock.advance(100)
        return await successful_work(context)

    async with runtime.running():
        original = (await runtime.run_task(types.TaskMetadata(ttl=LONG_TTL), complete)).task
    settled = await registry.get_task(original.task_id)
    assert settled.status == "completed"
    assert settled.last_updated_at == storage.wire_time(Clock.current)
    check_wire(original, settled)

    if operation == "expiry":
        Clock.advance(LONG_TTL - 1)
        assert await registry.get_task(original.task_id) is not None
        Clock.advance(1)
    else:
        Clock.advance(LONG_TTL - 101)
        assert await registry.get_task(original.task_id) is not None
        if operation == "eviction":
            await assert_full(registry)
        else:
            assert not await registry.delete_task(original.task_id), "deleted before advertised TTL"
        Clock.advance(1)
        replacement = await registry.create_task(types.TaskMetadata(), "replacement")
        assert replacement.task_id == "replacement"
    assert await registry.get_task(original.task_id) is None


class HeldWorker:
    def __init__(self, *, fail: bool = False) -> None:
        self.entered = asyncio.Event()
        self.released = asyncio.Event()
        self.exited = asyncio.Event()
        self.fail = fail
        self.context: TaskContext | None = None

    async def __call__(self, context: TaskContext) -> types.CallToolResult:
        self.context = context
        self.entered.set()
        try:
            await asyncio.wait_for(self.released.wait(), 3)
            if self.fail:
                raise RuntimeError("fixture worker failure")
            return await successful_work(context)
        finally:
            self.exited.set()


@pytest.mark.parametrize("polling", [False, True], ids=["no-readers", "polling-only"])
async def test_ttl_crossing_drain_without_parked_readers(
    registry, polling: bool, record_property
) -> None:
    runtime = TaskRuntime(registry)
    worker = HeldWorker()
    async with runtime.running():
        original = (await runtime.run_task(types.TaskMetadata(ttl=FLOOR), worker)).task
        try:
            await asyncio.wait_for(worker.entered.wait(), 3)
            Clock.advance(100)
            cancelled = await cancel(runtime, original.task_id)
            Clock.advance(FLOOR + 1)
            readers_during_drain = registry._waiters.get(original.task_id, 0)
            assert readers_during_drain == 0
            assert (await registry.get_record(original.task_id)).finished_at is None
            during = await registry.get_task(original.task_id)
            assert during is not None
            check_wire(original, during)
            await assert_full(registry)
            assert not await registry.delete_task(original.task_id), "deleted while worker draining"
        finally:
            worker.released.set()
    assert worker.exited.is_set()
    await assert_full(registry)
    settled = await registry.get_task(original.task_id)
    settled_at = (await registry.get_record(original.task_id)).finished_at
    assert settled_at == Clock.current
    check_wire(original, settled)
    assert settled.status == cancelled.status == "cancelled"
    assert settled.last_updated_at == cancelled.last_updated_at
    if polling:
        payload = await asyncio.wait_for(retrieve(runtime, original.task_id), 3)
        assert payload["content"] == [{"type": "text", "text": "settled marker"}]
    Clock.advance(FLOOR)
    assert await registry.get_task(original.task_id) is None
    await registry.create_task(types.TaskMetadata(), "replacement")
    record_property(
        "tasks_observation",
        {
            "readers_during_drain": readers_during_drain,
            "drained_past_wire_ttl": settled_at
            > Clock(2026, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=original.ttl),
            "retrieved_after_settlement": polling and bool(payload["content"]),
            "slot_reused": await registry.get_task("replacement") is not None,
        },
    )


@pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
@pytest.mark.parametrize("cancel_first", [False, True], ids=["complete-first", "cancel-first"])
async def test_public_terminal_winner(registry, cancel_first: bool, fail: bool) -> None:
    runtime = TaskRuntime(registry)
    worker = HeldWorker(fail=fail)
    async with runtime.running():
        original = (await runtime.run_task(types.TaskMetadata(ttl=FLOOR), worker)).task
        try:
            await asyncio.wait_for(worker.entered.wait(), 3)
            if cancel_first:
                Clock.advance(20)
                reply = await cancel(runtime, original.task_id)
                at_reply = await registry.get_task(original.task_id)
                assert at_reply.status == reply.status == "cancelled"
                assert at_reply.last_updated_at == reply.last_updated_at
                with pytest.raises((MCPError, ValueError)):
                    await cancel(runtime, original.task_id)
                Clock.advance(20)
                with suppress(ValueError):
                    await registry.record_progress(
                        original.task_id, status_message="late progress", progress={"late": True}
                    )
        finally:
            worker.released.set()
    final = await registry.get_task(original.task_id)
    check_wire(original, final)
    if cancel_first:
        assert final.model_dump() == at_reply.model_dump()
    else:
        assert final.status == ("failed" if fail else "completed")
        with pytest.raises((MCPError, ValueError)):
            await cancel(runtime, original.task_id)


async def test_stale_finalizer_cannot_change_reused_task_id(registry) -> None:
    runtime = TaskRuntime(registry)
    first = HeldWorker()
    first.released.set()
    async with runtime.running():
        original = (
            await runtime.run_task(types.TaskMetadata(ttl=FLOOR), first, task_id="reused")
        ).task
    assert (await registry.get_task(original.task_id)).status == "completed"
    original_outcome = await registry.get_result(original.task_id)
    assert first.context is not None
    rejected = types.ErrorData(code=-32603, message="duplicate finalizer")
    assert await registry.settle(original.task_id, first.context._owner, rejected) is None
    assert await registry.get_result(original.task_id) == original_outcome
    Clock.advance(FLOOR)
    assert await registry.get_task(original.task_id) is None
    Clock.advance(1)
    second = HeldWorker()
    async with runtime.running():
        replacement = (
            await runtime.run_task(types.TaskMetadata(ttl=FLOOR), second, task_id="reused")
        ).task
        try:
            await asyncio.wait_for(second.entered.wait(), 3)
            assert await registry.settle(original.task_id, first.context._owner, rejected) is None
            observed = await registry.get_task(replacement.task_id)
            assert observed.model_dump() == replacement.model_dump(), "stale owner changed new task"
            assert await registry.get_result(replacement.task_id) is None
            await assert_full(registry)
        finally:
            second.released.set()


async def test_both_reader_orders_hold_pins_until_copy(
    registry, monkeypatch, record_property
) -> None:
    runtime = TaskRuntime(registry)
    worker = HeldWorker()
    parked = [asyncio.Event(), asyncio.Event()]
    copying = [asyncio.Event(), asyncio.Event()]
    release_copy = [asyncio.Event(), asyncio.Event()]
    real_wait = registry.wait_for_update
    real_get = registry.get_result
    readers: list[asyncio.Task] = []

    async def observe_park(task_id: str) -> None:
        index = readers.index(asyncio.current_task())
        parked[index].set()
        await real_wait(task_id)

    async def pause_copy(task_id: str):
        index = readers.index(asyncio.current_task())
        copying[index].set()
        await asyncio.wait_for(release_copy[index].wait(), 3)
        return await real_get(task_id)

    monkeypatch.setattr(registry, "wait_for_update", observe_park)
    monkeypatch.setattr(registry, "get_result", pause_copy)
    try:
        async with runtime.running():
            original = (await runtime.run_task(types.TaskMetadata(ttl=FLOOR), worker)).task
            task_id = original.task_id
            try:
                await asyncio.wait_for(worker.entered.wait(), 3)
                readers.append(asyncio.create_task(retrieve(runtime, task_id)))
                await asyncio.wait_for(parked[0].wait(), 3)
                Clock.advance(20)
                await cancel(runtime, task_id)
                readers.append(asyncio.create_task(retrieve(runtime, task_id)))
                await asyncio.wait_for(parked[1].wait(), 3)
                Clock.advance(FLOOR + 1)
                assert not any(
                    event.is_set() for event in copying
                ), "reader woke to copy before exit"
                assert registry._waiters.get(task_id, 0) == 2
                await assert_full(registry)
            finally:
                worker.released.set()
        await asyncio.wait_for(asyncio.gather(*(event.wait() for event in copying)), 3)
        Clock.advance(FLOOR + 1)
        pin_counts = []
        for index in range(2):
            pin_count = registry._waiters.get(task_id, 0)
            pin_counts.append(pin_count)
            assert pin_count == 2 - index, "reader pin dropped before copy"
            assert await registry.get_task(task_id) is not None
            await assert_full(registry)
            assert not await registry.delete_task(task_id), "deleted with a reader pin held"
            release_copy[index].set()
            await asyncio.wait_for(asyncio.shield(readers[index]), 3)
        assert readers[0].result() == readers[1].result()
        assert readers[0].result()["content"] == [{"type": "text", "text": "settled marker"}]
        await registry.create_task(types.TaskMetadata(), "replacement")
        record_property(
            "tasks_observation",
            {
                "pins_before_copy": pin_counts,
                "pins_after_copy": registry._waiters.get(task_id, 0),
                "identical_results": readers[0].result() == readers[1].result(),
                "slot_reused": await registry.get_task("replacement") is not None,
            },
        )
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)


@pytest.mark.parametrize("end", ("reader-cancel", "registry-cleanup"))
async def test_parked_reader_releases_its_pin(registry, monkeypatch, end):
    runtime = TaskRuntime(registry)
    parked = asyncio.Event()
    wait_for_update = registry.wait_for_update

    async def observe(task_id):
        parked.set()
        await wait_for_update(task_id)

    monkeypatch.setattr(registry, "wait_for_update", observe)
    worker = HeldWorker()
    async with runtime.running():
        task = (await runtime.run_task(types.TaskMetadata(), worker)).task
        reader = asyncio.create_task(retrieve(runtime, task.task_id))
        try:
            await asyncio.wait_for(parked.wait(), 3)
            assert registry._waiters == {task.task_id: 1}
            if end == "reader-cancel":
                reader.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await reader
                assert (await registry.get_task(task.task_id)).status == "working"
                await assert_full(registry)
            else:
                registry.cleanup()
                with pytest.raises(MCPError) as missing:
                    await asyncio.wait_for(reader, 3)
                assert missing.value.error.model_dump(exclude_unset=True) == {
                    "code": -32602,
                    "message": "Task not found",
                }
            assert not registry._waiters
        finally:
            if not reader.done():
                reader.cancel()
            worker.released.set()
    assert not registry._update_events
