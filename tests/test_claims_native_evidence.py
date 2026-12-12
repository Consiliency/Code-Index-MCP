"""Synthetic captures only. No client, installed runtime or network is used."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import collect_mcp_client_progress as collector
from scripts import mcp_client_measurement_server as adapter
from scripts import protocol_receipts as r
from scripts.collect_mcp_client_progress import MS, SECOND
from tests import claims_successor_fixture as fx
from tests.test_claims_successor import read, reseal


def test_adapter_projects_the_sent_typed_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "version", lambda _: "fixture")
    key = "a" * 64
    request = (int, 42)
    tokens = [0, "0", "private-token-sentinel"]
    expected = [adapter.token_projection(key, request, adapter.typed_id(t)) for t in tokens]
    assert [t["token_zero"] for t in expected] == [True, False, False]
    assert len({t["token_sha256"] for t in expected}) == 3
    assert expected[0] != adapter.token_projection(key, (str, "42"), (int, 0))
    assert expected[0] != adapter.token_projection("b" * 64, request, (int, 0))
    assert adapter.typed_id(False) is None

    async def exercise() -> None:
        frames = []
        writer = SimpleNamespace(
            write=frames.append,
            is_closing=lambda: False,
            transport=SimpleNamespace(
                get_write_buffer_size=lambda: 0, get_write_buffer_limits=lambda: (0, 1)
            ),
        )
        for token, projection in zip(tokens, expected, strict=True):
            server = adapter.Adapter("emitting", "fixture", arm_key=key)
            server.output = SimpleNamespace(writer=writer)
            active = server.begin(object(), 42, token)
            server.emit(active, 1)
            server.emit(active, 2)  # rate limited
            sent = json.loads(frames.pop())["params"]["progressToken"]
            assert type(sent) is type(token) and sent == token
            (update,) = active.updates
            assert update == {
                **projection,
                "call_sha256": adapter.call_digest(key, request),
                "sent_ns": update["sent_ns"],
                "value": 1,
            }
            assert update["sent_ns"] > 0 and "private-token-sentinel" not in json.dumps(update)

    asyncio.run(exercise())


def test_arm_capture_includes_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter((1, 2))
    run = fx.arm("baseline", True)
    run["native"].pop("capture")
    monkeypatch.setattr(collector, "observe_arm", lambda *_: run)

    def monotonic_ns() -> int:
        assert not list(tmp_path.iterdir())
        return next(ticks)

    monkeypatch.setattr(collector, "time", SimpleNamespace(monotonic_ns=monotonic_ns))
    observed = collector.run_arm(tmp_path, {}, {}, "baseline", "suppressed")
    assert observed["native"]["capture"] == {"setup_started_ns": 1, "drained_ns": 2}


def test_join_rejects_coincident_writers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = fx.arm

    def simultaneous(label: str, token: bool) -> dict:
        run = original(label, token)
        if label == "probe":
            baseline = original("baseline", True)
            for key in ("writer_started_ns", "writer_settled_ns"):
                run["work"][key] = baseline["work"][key]
            run["native"].update(
                started_ns=baseline["native"]["started_ns"], capture=baseline["native"]["capture"]
            )
            sent = run["native"]["started_ns"] + 200 * MS
            run["work"]["updates"][0]["sent_ns"] = sent
            run["native"]["events"][0]["observed_ns"] = sent + MS
        return run

    monkeypatch.setattr(fx, "arm", simultaneous)
    manifest = fx.prepare(tmp_path, True)
    with pytest.raises(r.ReceiptError, match="claims_native_chronology"):
        read(tmp_path, manifest, monkeypatch)


def test_timed_out_writers_still_consume_full_serial_time() -> None:
    runs = {"feasibility": fx.arm("cheap", True)}
    for label, offset in (("baseline", 4), ("probe", 1205)):
        run = runs[label] = fx.arm(label, True)
        start = offset * SECOND
        end = start + 1200 * SECOND
        run["native"].update(
            outcome="timeout",
            elapsed_ms=5000,
            started_ns=start,
            capture={"setup_started_ns": start - MS, "drained_ns": end + MS},
        )
        run["work"].update(writer_started_ns=start, writer_settled_ns=end)
    with pytest.raises(r.ReceiptError, match="claims_native_chronology"):
        collector.capture_usage(runs, 28 * SECOND)
    usage = collector.capture_usage(dict(reversed(runs.items())), 2406 * SECOND)
    assert usage["full_ns"] == 2400 * SECOND and usage["full_arms"] == 2
    assert usage["feasibility_ns"] == 1200 * MS
    assert usage["drain_ns"] == 802 * MS
    assert usage["setup_ns"] == 3998 * MS


@pytest.mark.parametrize("component", ["setup", "drain"])
def test_d4_is_shared_across_authorizations(component: str) -> None:
    runs = {label: fx.arm(label, True) for label in ("baseline", "probe")}
    runs["feasibility"] = fx.arm("cheap", True)
    delivery = {"delivered": fx.arm("delivered", True)}
    if component == "setup":
        # The first interval has 899 s setup. Delivery needs another 1.5 s.
        duration = 914 * SECOND
    else:
        runs["probe"]["native"]["capture"]["drained_ns"] += 1185 * SECOND
        duration = 1213 * SECOND
    previous = collector.capture_usage(runs, duration)
    collector.capture_usage(delivery, 8 * SECOND)
    with pytest.raises(r.ReceiptError, match="claims_native_budget"):
        collector.capture_usage(delivery, 8 * SECOND, previous)


def test_join_charges_captures_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = fx.prepare(tmp_path, True)
    inputs, gaps = read(tmp_path, manifest, monkeypatch)
    assert not gaps
    measured = inputs["measure"]["d4_usage"]
    cumulative = inputs["progress"]["d4_usage"]
    receipt = r.load(tmp_path / "progress/client-progress-delivered.json")
    assert measured["full_arms"] == 2 and cumulative["full_arms"] == 3
    assert sum(v for k, v in cumulative.items() if k.endswith("_ns")) == (
        28 * SECOND + receipt["collected_ns"] - receipt["started_ns"]
    )


@pytest.mark.parametrize(
    ("target", "field", "bad"),
    [
        ("backend", "july_discovery", False),
        ("backend", "july_status", False),
        ("backend", "july_status", 1),
        ("backend", "legacy", True),
        ("work", "token_zero", False),
        ("native", "token_sha256", "e" * 64),
        ("update", "token_sha256", "e" * 64),
        ("update", "token_zero", False),
        ("update", "token_zero", 1),
        ("update", "token_type", "str"),
        ("update", "call_sha256", "e" * 64),
        ("update", "ms", 1200),
        ("update", "value", 4),
        ("event", "token_sha256", "e" * 64),
        ("event", "value", 2),
        ("event", "observed_ns", 1),
        ("event", "raw", "sentinel"),
    ],
)
def test_delivery_needs_observed_session_and_matching_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, field: str, bad: object
) -> None:
    manifest = fx.prepare(tmp_path, True)
    name = "native.json" if target in {"event", "native"} else "backend.json"
    body = r.load(tmp_path / "progress" / name)
    if target in {"event", "update"}:
        row = body[target + "s"][0]
    else:
        row = body["work"] if target == "work" else body
    row[field] = bad
    reseal(tmp_path, "progress", name, body)
    with pytest.raises(r.ReceiptError, match="claims_delivery|native_"):
        read(tmp_path, manifest, monkeypatch)


def timed_probe(resets_ms: list[int]) -> tuple[dict, dict]:
    """Construct independent native deadline observations for the same sends."""
    base = fx.arm("baseline", True)
    base["native"].update(outcome="timeout", elapsed_ms=5000)
    probe = fx.arm("probe", True)
    native, work = probe["native"], probe["work"]
    start = native["started_ns"]
    native.update(elapsed_ms=15000, visible="none", reset="observed", events=[])
    native["capture"]["drained_ns"] = start + 16 * SECOND
    work.update(writer_settled_ns=start + 14900 * MS, updates=[], synthetic_updates=len(resets_ms))
    for value, ms in enumerate(resets_ms, 1):
        correlation = {key: native[key] for key in collector.CORRELATION}
        observed = start + ms * MS
        work["updates"].append({**correlation, "value": value, "sent_ns": observed - MS})
        native["events"].append(
            {
                **correlation,
                "value": value,
                "kind": "reset",
                "observed_ns": observed,
                "deadline_ns": observed + 5 * SECOND,
            }
        )
    return base, probe


@pytest.mark.parametrize("resets", [[4000], [4000, 9000, 12000], [5000, 9000, 12000]])
def test_measured_mitigation_requires_each_extension(resets: list[int]) -> None:
    base, probe = timed_probe(resets)
    assert collector.decision(base, probe) == ("open", "comparison_inconclusive")


@pytest.mark.parametrize(
    "fault", ["count", "token", "deadline", "reused", "unobserved", "baseline"]
)
def test_measured_resets_are_independent_of_sends(fault: str) -> None:
    base, probe = timed_probe([4000, 8000, 12000])
    assert collector.decision(base, probe) == ("adopt", "native_deadline_mitigation")
    native, work = probe["native"], probe["work"]
    if fault == "count":
        work["synthetic_updates"] = 1
    elif fault == "token":
        work["updates"][1]["token_sha256"] = "0" * 64
    elif fault == "deadline":
        native["events"][1]["deadline_ns"] += 1
    elif fault == "reused":
        native["events"][1]["value"] = 1
    elif fault == "unobserved":
        native["events"].clear()
    else:
        base["native"]["reset"] = "observed"
    assert collector.decision(base, probe) == ("open", "comparison_inconclusive")


@pytest.mark.parametrize("where", ["probe", "delivered"])
def test_visible_benefit_cannot_retroactively_extend_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    original = fx.arm

    def late(label: str, token: bool) -> dict:
        run = original(label, token)
        if label == where:
            native, work = run["native"], run["work"]
            native["elapsed_ms"] = 6000
            sent = native["started_ns"] + 5900 * MS
            work["writer_settled_ns"] = sent + 50 * MS
            work["updates"][0]["sent_ns"] = sent
            native["events"][0]["observed_ns"] = sent + MS
        return run

    monkeypatch.setattr(fx, "arm", late)
    with pytest.raises(r.ReceiptError, match="claims_progress_deadline|measure_native_disposition"):
        manifest = fx.prepare(tmp_path, True)
        read(tmp_path, manifest, monkeypatch)


def test_visible_advance_before_actual_timeout_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = fx.arm

    def timeout(label: str, token: bool) -> dict:
        run = original(label, token)
        if label != "cheap":
            native = run["native"]
            native.update(outcome="timeout", elapsed_ms=5000)
            run["work"]["writer_settled_ns"] = native["started_ns"] + 6 * SECOND
        return run

    monkeypatch.setattr(fx, "arm", timeout)
    manifest = fx.prepare(tmp_path, True)
    inputs, gaps = read(tmp_path, manifest, monkeypatch)
    assert not gaps and inputs["progress"]["benefit"] == "native_visible_advance"
    assert inputs["progress"]["observation"]["outcome"] == "timeout"
