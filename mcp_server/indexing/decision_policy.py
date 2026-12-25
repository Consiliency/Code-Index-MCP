"""Opt-in Jev decisions for verified file windows and selected search evidence."""

import asyncio
import json
import math
import os
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PureWindowsPath
from typing import Literal, get_args

from mcp_server.config import settings
from mcp_server.config.settings import DecisionMode

SUMMARY_LAYOUT = "jev-latest/summary-v1"
ROLE_LAYOUT = "jev-latest/role-v1"
type Role = Literal["defines", "calls", "tests", "config"]
ROLES = get_args(Role.__value__)
_MAX_STATE_BYTES = 64 * 1024
_MAX_SECONDS = 2.0


@dataclass(frozen=True, repr=False)
class SummarySlot:
    """Verified, one-based inclusive span. Keep the local identity off the wire."""

    chunk_id: str
    symbol: str
    line_start: int
    line_end: int
    parent: str = ""
    prior_diff: str | None = None


@dataclass(frozen=True)
class Probabilities:
    """Two independent Jev predicates, also used for per-shape thresholds."""

    self_describing: float
    cosmetic_diff: float

    def __post_init__(self) -> None:
        for value in (self.self_describing, self.cosmetic_diff):
            if type(value) is not float or not 0.0 <= value <= 1.0:
                raise ValueError("invalid_probability")


type Answers = Mapping[str, Mapping[str, float]]


@dataclass(frozen=True)
class SummaryFixture:
    """Offline injection only. Calibration never authorizes a live enforce call."""

    layout: str
    thresholds: Mapping[int, Probabilities]
    predict: Callable[[str], Awaitable[Answers]] = field(repr=False)


@dataclass(frozen=True)
class SummaryDecision:
    """Diagnostic scores. The fixture flag is for offline calibration only.

    Production summary enforcement uses local evidence and never consults these scores.
    """

    reason: str
    attempted: bool = False
    scores: tuple[tuple[str, Probabilities], ...] = field(default=(), repr=False)
    thresholds: Probabilities | None = None
    can_enforce: bool = False


def _state(language: str, file_content: str, slots: tuple[SummarySlot, ...]) -> str:
    if (
        language != "python"
        or len(file_content) > _MAX_STATE_BYTES
        or not file_content.strip()
        or len(slots) not in (1, 4)
        or len({slot.chunk_id for slot in slots}) != len(slots)
    ):
        raise ValueError("invalid_context")
    line_count = len(file_content.splitlines())
    evidence = {}
    for i, slot in enumerate(slots, 1):
        if (
            not isinstance(slot, SummarySlot)
            or not isinstance(slot.chunk_id, str)
            or not slot.chunk_id.strip()
            or not isinstance(slot.symbol, str)
            or not slot.symbol.strip()
            or not isinstance(slot.parent, str)
            or not isinstance(slot.prior_diff, str | None)
            or len(slot.symbol) + len(slot.parent) + len(slot.prior_diff or "") > _MAX_STATE_BYTES
            or type(slot.line_start) is not int
            or type(slot.line_end) is not int
            or not 1 <= slot.line_start <= slot.line_end <= line_count
            or any(
                slot.line_start <= other.line_end and other.line_start <= slot.line_end
                for other in slots[: i - 1]
            )
        ):
            raise ValueError("invalid_slot")
        evidence[f"slot_{i}"] = {
            "symbol": slot.symbol,
            "parent": slot.parent,
            "line_start": slot.line_start,
            "line_end": slot.line_end,
            "prior_diff": slot.prior_diff,
        }
    state = json.dumps(
        {"language": language, "file_content": file_content, "slots": evidence},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(state.encode()) > _MAX_STATE_BYTES:
        raise ValueError("oversized_context")
    return state


def _project(
    answers: Answers, slots: tuple[SummarySlot, ...]
) -> tuple[tuple[str, Probabilities], ...]:
    # Jev can return extra keys. Never accept a remote ID or partial batch.
    scores = []
    for i, slot in enumerate(slots, 1):
        row = answers[f"slot_{i}"]
        scores.append((slot.chunk_id, Probabilities(row["self_describing"], row["cosmetic_diff"])))
    return tuple(scores)


async def decide_summary(
    *,
    language: str,
    file_content: str,
    slots: Sequence[SummarySlot],
    deadline: float,
    cancel_check: Callable[[], bool] | None = None,
    fixture: SummaryFixture | None = None,
) -> SummaryDecision:
    """Score a verified snapshot under an absolute time.monotonic() deadline.

    The caller owns snapshot verification, request limits and independent syntax
    and predecessor checks. Shadow scores are diagnostic only. A cancelled caller
    must stop even when no scores are returned.
    """
    mode = settings.summary_decision_mode()
    if mode is DecisionMode.OFF:
        return SummaryDecision("off")
    if not math.isfinite(deadline):
        return SummaryDecision("timeout")
    deadline = min(deadline, time.monotonic() + _MAX_SECONDS)
    request = _JevRequest(SUMMARY_LAYOUT, mode, deadline, cancel_check)
    if reason := request.stop_reason():
        return SummaryDecision(reason)
    if len(slots) not in (1, 4):
        return SummaryDecision("invalid_context")
    frozen = tuple(slots)
    thresholds = None
    if fixture is not None:
        thresholds = fixture.thresholds.get(len(frozen))
        if fixture.layout != SUMMARY_LAYOUT or not isinstance(thresholds, Probabilities):
            return SummaryDecision("uncalibrated")
    elif mode is DecisionMode.ENFORCE:
        return SummaryDecision("uncalibrated")
    try:
        state = _state(language, file_content, frozen)
    except TypeError, ValueError, AttributeError:
        return SummaryDecision("invalid_context")

    reply = await request.ask(state, len(frozen), fixture)
    if reply.reason != "ok":
        return SummaryDecision(reply.reason, request.attempted)
    try:
        scores = _project(reply.answers, frozen)
    except KeyError, TypeError, ValueError:
        return SummaryDecision("invalid_response", attempted=True)
    except TimeoutError:
        return SummaryDecision("timeout", attempted=True)
    except Exception:
        return SummaryDecision("unavailable", attempted=True)
    if reason := request.stop_reason():
        return SummaryDecision(reason, attempted=True)
    return SummaryDecision("ok", True, scores, thresholds, mode is DecisionMode.ENFORCE)


@dataclass(frozen=True, slots=True, repr=False)
class RoleSlot:
    """Selected snippet with an optional one-based inclusive span.

    The unique candidate ID and zero-based baseline position stay local.
    """

    candidate_id: str
    position: int
    relative_path: str
    snippet: str
    line_start: int | None = None
    line_end: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class RoleScore:
    """A probability bound to its original hit, independent of the remote response order."""

    candidate_id: str
    position: int
    relevance: float

    def __post_init__(self) -> None:
        if type(self.relevance) is not float or not 0.0 <= self.relevance <= 1.0:
            raise ValueError("invalid_probability")


@dataclass(frozen=True)
class RoleFixture:
    """Offline predictor and minimum relevance by batch size for this exact rubric."""

    layout: str
    thresholds: Mapping[int, float]
    predict: Callable[[str], Awaitable[Answers]] = field(repr=False)


@dataclass(frozen=True)
class RoleDecision:
    """All scores in input order or none. Shadow scores never authorize reordering."""

    reason: str
    attempted: bool = False
    scores: tuple[RoleScore, ...] = field(default=(), repr=False)
    threshold: float | None = None
    can_enforce: bool = False


def _role_state(query: str, role: Role, slots: tuple[RoleSlot, ...]) -> str:
    if (
        type(role) is not str
        or role not in ROLES
        or type(query) is not str
        or len(query) > _MAX_STATE_BYTES
        or not query.strip()
        or len(slots) not in (1, 4)
    ):
        raise ValueError("invalid_context")
    evidence = {}
    ids = set()
    positions = set()
    for i, slot in enumerate(slots, 1):
        if (
            not isinstance(slot, RoleSlot)
            or any(
                type(text) is not str or len(text) > _MAX_STATE_BYTES or not text.strip()
                for text in (slot.candidate_id, slot.relative_path, slot.snippet)
            )
            or slot.candidate_id in ids
            or type(slot.position) is not int
            or slot.position < 0
            or slot.position in positions
        ):
            raise ValueError("invalid_slot")
        path = PureWindowsPath(slot.relative_path)
        if path.anchor or not path.parts or ".." in path.parts or "\x00" in slot.relative_path:
            raise ValueError("invalid_path")
        ids.add(slot.candidate_id)
        positions.add(slot.position)
        row: dict[str, str | int] = {"relative_path": slot.relative_path, "snippet": slot.snippet}
        if slot.line_start is not None or slot.line_end is not None:
            if (
                type(slot.line_start) is not int
                or type(slot.line_end) is not int
                or not 1 <= slot.line_start <= slot.line_end <= 2**63 - 1
            ):
                raise ValueError("invalid_span")
            row.update(line_start=slot.line_start, line_end=slot.line_end)
        evidence[f"slot_{i}"] = row
    state = json.dumps(
        {"query": query, "role": role, "slots": evidence},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    if len(state.encode()) > _MAX_STATE_BYTES:
        raise ValueError("oversized_context")
    return state


async def decide_role(
    *,
    query: str,
    role: Role,
    slots: Sequence[RoleSlot],
    deadline: float,
    cancel_check: Callable[[], bool] | None = None,
    fixture: RoleFixture | None = None,
    expected_mode: DecisionMode | None = None,
    begin_attempt: Callable[[], bool] | None = None,
) -> RoleDecision:
    """Score one batch of one or four selected hits without filtering or caching.

    The consumer freezes the mode and one absolute time.monotonic() deadline
    across all batches and fallback, reserving time for generation checks and
    return. Pass both unchanged to every batch. The per-call cap cannot extend
    that budget. Discard partial rankings on any failure or cancellation. Only
    an injected offline fixture can authorize a permutation.

    A synchronous adapter may atomically count or veto dispatch via
    begin_attempt. The hook must be nonblocking and return False if stopped.
    """
    mode = settings.role_decision_mode()
    if mode is DecisionMode.OFF:
        return RoleDecision("off")
    if expected_mode is not None and expected_mode is not mode:
        return RoleDecision("denied")
    if not math.isfinite(deadline):
        return RoleDecision("timeout")
    deadline = min(deadline, time.monotonic() + _MAX_SECONDS)
    request = _JevRequest(ROLE_LAYOUT, mode, deadline, cancel_check, begin_attempt)
    if reason := request.stop_reason():
        return RoleDecision(reason)
    if len(slots) not in (1, 4):
        return RoleDecision("invalid_context")
    frozen = tuple(slots)
    threshold = None
    if fixture is not None:
        threshold = fixture.thresholds.get(len(frozen))
        if (
            fixture.layout != ROLE_LAYOUT
            or type(threshold) is not float
            or not 0.0 <= threshold <= 1.0
            or not callable(fixture.predict)
        ):
            return RoleDecision("uncalibrated")
    elif mode is DecisionMode.ENFORCE:
        return RoleDecision("uncalibrated")
    try:
        state = _role_state(query, role, frozen)
    except TypeError, ValueError:
        return RoleDecision("invalid_context")

    reply = await request.ask(state, len(frozen), fixture)
    if reply.reason != "ok":
        return RoleDecision(reply.reason, request.attempted)
    try:
        scores = tuple(
            RoleScore(slot.candidate_id, slot.position, reply.answers[f"slot_{i}"]["relevance"])
            for i, slot in enumerate(frozen, 1)
        )
    except KeyError, TypeError, ValueError:
        return RoleDecision("invalid_response", attempted=True)
    except TimeoutError:
        return RoleDecision("timeout", attempted=True)
    except Exception:
        return RoleDecision("unavailable", attempted=True)
    if reason := request.stop_reason():
        return RoleDecision(reason, attempted=True)
    return RoleDecision("ok", True, scores, threshold, mode is DecisionMode.ENFORCE)


@dataclass(frozen=True)
class _JevReply:
    reason: str
    answers: Answers = field(default_factory=dict, repr=False)


# Hold strong references through cancellation cleanup. Reserve capacity before
# starting work, since every in-flight predictor could resist cancellation.
_MAX_PENDING = 32
_pending: set[asyncio.Task[_JevReply]] = set()
_pending_lock = threading.Lock()


def _retire(task: asyncio.Task[_JevReply]) -> None:
    with _pending_lock:
        _pending.discard(task)
    if not task.cancelled():
        task.exception()


@dataclass
class _JevRequest:
    """One guarded invocation. Clients, credentials and answers are never cached."""

    layout: str
    mode: DecisionMode
    deadline: float
    cancel_check: Callable[[], bool] | None
    begin_attempt: Callable[[], bool] | None = None
    attempted: bool = field(default=False, init=False)
    owner: asyncio.Task | None = field(default_factory=asyncio.current_task, init=False, repr=False)

    def stop_reason(self) -> str | None:
        if self.owner is None or self.owner.cancelling():
            return "cancelled"
        if self.cancel_check is not None and self.cancel_check():
            return "cancelled"
        if self.layout == SUMMARY_LAYOUT:
            allowed = settings.summary_decisions_allowed(self.mode)
        else:
            allowed = self.layout == ROLE_LAYOUT and settings.role_decisions_allowed(self.mode)
        if not allowed:
            return "denied"
        if self.deadline - time.monotonic() < 0.001:
            return "timeout"
        return None

    def remaining_ms(self) -> int:
        ms = int((self.deadline - time.monotonic()) * 1000)
        if ms < 1:
            raise TimeoutError
        return ms

    async def ask(
        self, state: str, count: int, fixture: SummaryFixture | RoleFixture | None
    ) -> _JevReply:
        """Bound the wait, even if the bridge suppresses CancelledError.

        The loop owner must keep driving pending cleanup before closing the
        loop. asyncio.run waits for such cleanup during its own shutdown.
        """
        with _pending_lock:
            if len(_pending) >= _MAX_PENDING:
                return _JevReply("unavailable")
            task = asyncio.create_task(self._run(state, count, fixture), eager_start=False)
            _pending.add(task)
            task.add_done_callback(_retire)
        try:
            done, _ = await asyncio.wait({task}, timeout=self.deadline - time.monotonic())
            if not done:
                return _JevReply(self.stop_reason() or "timeout")
            reply = task.result()
            if reply.reason == "ok" and (reason := self.stop_reason()):
                return _JevReply(reason)
            return reply
        finally:
            if not task.done():
                # A late constructor may swallow cancellation and return a
                # client. Revoke its authority before requesting cancellation.
                self.owner = None
                task.cancel()

    def _start_attempt(self) -> bool:
        # The adapter atomically accepts and counts the dispatch or vetoes it.
        # No further cancellation checks or awaits between acceptance and launch.
        if self.begin_attempt is not None and not self.begin_attempt():
            return False
        self.attempted = True
        return True

    async def _run(
        self, state: str, count: int, fixture: SummaryFixture | RoleFixture | None
    ) -> _JevReply:
        try:
            if reason := self.stop_reason():
                return _JevReply(reason)
            if fixture is None:
                return await self._send_shadow(state, count)
            if not self._start_attempt():
                return _JevReply("timeout")
            return _JevReply("ok", await fixture.predict(state))
        except asyncio.CancelledError as exc:
            # The bridge may win the timer race. Its tag identifies the
            # source, not the cause. Attribute timeout only when the local
            # budget is spent, after checking cancellation and permissions.
            if fixture is None and (tag := getattr(exc, "reason", None)) is not None:
                from baml_bridge import BamlCancelledError

                if isinstance(tag, BamlCancelledError):
                    return _JevReply(self.stop_reason() or "cancelled")
            raise
        except TimeoutError:
            return _JevReply("timeout")
        except Exception:
            # Bridge errors may include the prompt, source, credential or response.
            return _JevReply("unavailable")

    async def _send_shadow(self, state: str, count: int) -> _JevReply:
        if self.mode is not DecisionMode.SHADOW:
            return _JevReply("uncalibrated")
        if not settings.hosted_api_key(os.environ.get("TYPESAFE_API_KEY")):
            return _JevReply("missing_credential")
        if reason := self.stop_reason():
            return _JevReply(reason)
        from baml_bridge import BamlError

        import baml_sdk

        if reason := self.stop_reason():
            return _JevReply(reason)
        if self.layout == SUMMARY_LAYOUT:
            construct = baml_sdk.SummaryDecisionClient
            invoke = baml_sdk.DecideSummaryOne if count == 1 else baml_sdk.DecideSummaryFour
        else:
            construct = baml_sdk.RoleDecisionClient
            invoke = baml_sdk.DecideRoleOne if count == 1 else baml_sdk.DecideRoleFour
        ms = self.remaining_ms()
        client = await construct(ms, _baml={"timeout_ms": ms})
        if reason := self.stop_reason():
            return _JevReply(reason)
        # The generated HTTP client carries its own timeout in addition to
        # the bridge's per-invocation timeout. Charge construction to both.
        if isinstance(client, baml_sdk.vendor.typesafeai.Client):
            client.timeout = baml_sdk.baml.time.Duration(
                _nanoseconds=self.remaining_ms() * 1_000_000
            )
        ms = self.remaining_ms()
        if not self._start_attempt():
            return _JevReply("timeout")
        try:
            result = await invoke(state, client, _baml={"timeout_ms": ms})
            if reason := self.stop_reason():
                return _JevReply(reason)
            answers = result.model_dump()
        except BamlError as exc:
            if reason := self.stop_reason():
                return _JevReply(reason)
            if isinstance(
                exc.value,
                (baml_sdk.ai.errors.InvalidResponse, baml_sdk.ai.errors.ParseFailed),
            ):
                return _JevReply("invalid_response")
            if isinstance(exc.value, baml_sdk.baml.errors.Timeout):
                return _JevReply("timeout")
            return _JevReply("unavailable")
        return _JevReply("ok", answers)
