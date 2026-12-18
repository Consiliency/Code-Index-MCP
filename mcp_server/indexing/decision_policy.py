"""Opt-in Jev decisions for one verified file window. No generation or writes."""

import asyncio
import json
import math
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field

from mcp_server.config import settings
from mcp_server.config.settings import DecisionMode

SUMMARY_LAYOUT = "jev-latest/summary-v1"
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
    """All scores in selection order or none. Only a fixture can enable enforcement."""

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
    attempted = False

    def stopped() -> SummaryDecision | None:
        if cancel_check is not None and cancel_check():
            return SummaryDecision("cancelled", attempted)
        if not settings.summary_decisions_allowed(mode):
            return SummaryDecision("denied", attempted)
        if deadline - time.monotonic() < 0.001:
            return SummaryDecision("timeout", attempted)
        return None

    def remaining_ms() -> int:
        ms = int((deadline - time.monotonic()) * 1000)
        if ms < 1:
            raise TimeoutError
        return ms

    if stop := stopped():
        return stop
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

    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            if stop := stopped():
                return stop
            answers: Answers
            if fixture is None:
                if not os.environ.get("TYPESAFE_API_KEY", "").strip():
                    return SummaryDecision("missing_credential")
                if stop := stopped():
                    return stop
                from baml_bridge import BamlError

                import baml_sdk

                if stop := stopped():
                    return stop
                ms = remaining_ms()
                client = await baml_sdk.SummaryDecisionClient(ms, _baml={"timeout_ms": ms})
                invoke = (
                    baml_sdk.DecideSummaryOne if len(frozen) == 1 else baml_sdk.DecideSummaryFour
                )

                if stop := stopped():
                    return stop
                ms = remaining_ms()
                attempted = True
                try:
                    result = await invoke(state, client, _baml={"timeout_ms": ms})
                except BamlError as exc:
                    if stop := stopped():
                        return stop
                    if isinstance(
                        exc.value,
                        (baml_sdk.ai.errors.InvalidResponse, baml_sdk.ai.errors.ParseFailed),
                    ):
                        return SummaryDecision("invalid_response", attempted)
                    if isinstance(exc.value, baml_sdk.baml.errors.Timeout):
                        return SummaryDecision("timeout", attempted)
                    return SummaryDecision("unavailable", attempted)
                answers = result.model_dump()
            else:
                attempted = True
                answers = await fixture.predict(state)
            if stop := stopped():
                return stop
            try:
                scores = _project(answers, frozen)
            except KeyError, TypeError, ValueError:
                return SummaryDecision("invalid_response", attempted)
            return SummaryDecision(
                "ok", attempted, scores, thresholds, mode is DecisionMode.ENFORCE
            )
    except TimeoutError:
        return SummaryDecision("timeout", attempted)
    except Exception:
        # Bridge errors may include the prompt, source, credential or response.
        return SummaryDecision("unavailable", attempted)
