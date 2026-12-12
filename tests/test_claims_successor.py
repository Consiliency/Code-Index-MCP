"""Offline CLAIMS contract checks. The synthetic runner cannot qualify a product."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts import claims_evidence as evidence
from scripts import claims_successor as successor
from scripts import protocol_receipts as r
from tests import claims_successor_fixture as fx


def command(
    base: Path, *, driver: bool = False, fixture: bool = True
) -> subprocess.CompletedProcess:
    python = str(base / "fixture-python") if fixture else sys.executable
    manifest = str(base / "final.json")
    root = str(base / "integrated")
    argv = (
        ["bash", "scripts/check_mcp_protocol_phase.sh", "CLAIMS"]
        if driver
        else [
            python,
            "scripts/protocol_receipts.py",
            "reconcile-integrated",
            "--phase",
            "CLAIMS",
            "--manifest",
            manifest,
            "--root",
            root,
            "--mode",
            "final",
        ]
    )
    return subprocess.run(
        argv,
        cwd=fx.CHECKOUT,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "MCP_PROTOCOL_RUN_MANIFEST": manifest,
            "MCP_PROTOCOL_EVIDENCE_ROOT": root,
            "MCP_PROTOCOL_VERIFIER_PYTHON": python,
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )


def check_integrated_chronology(base: Path) -> None:
    """Keep the byte pins intact while moving evidence outside its actual stage."""
    root = base / "integrated"
    manifest = base / "final.json"
    wire = base / "replay/wire.json"
    status = root / "replay.status"
    first = root / "pytest-claims-docs.json"
    tools = root / "pytest-claims-tools.json"
    for path, when, reason in (
        (wire, 1, "claims_replay_chronology"),
        (status, 1, "claims_replay_chronology"),
        (status, first.stat().st_mtime_ns + 1, "claims_group_chronology"),
        (
            tools,
            (root / "completion-claims-wire.json").stat().st_mtime_ns - 1,
            "claims_group_chronology",
        ),
        (root / "tools-installed-2024-11-05.json", 1, "claims_matrix_chronology"),
        (
            root / "tools-installed-2025-03-26.json",
            tools.stat().st_mtime_ns + 1,
            "claims_matrix_chronology",
        ),
        (
            root / "tools-readiness-2025-11-25.json",
            (root / "completion-claims-wire.json").stat().st_mtime_ns - 1,
            "claims_matrix_chronology",
        ),
    ):
        stat = path.stat()
        os.utime(path, ns=(when, when))
        with pytest.raises(r.ReceiptError, match=reason):
            r.reconcile_claims(manifest, root, "final")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    # Even with freshly bound bytes and a much later reader, the replay must
    # have finished before the original wire write and the first group.
    originals = [(path, r.load(path), path.stat()) for path in (wire, status)]
    fx.replace(wire, {**r.load(wire), "elapsed_ns": 200 * 10**9})
    fx.replace(status, {**r.load(status), "wire_sha256": r.digest(wire)})
    for path, _, stat in originals:
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    later = time.time_ns() + 300 * 10**9
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "time_ns", lambda: later)
        with pytest.raises(r.ReceiptError, match="claims_replay_chronology"):
            r.reconcile_claims(manifest, root, "final")
    for path, value, stat in originals:
        fx.replace(path, value)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.mark.parametrize("decision", ["decline", "adopt"])
def test_both_entry_points(tmp_path: Path, decision: str) -> None:
    manifest = fx.prepare(tmp_path, decision == "adopt")
    wrapper = tmp_path / "fixture-python"
    wrapper.write_text(
        f"#!{sys.executable}\nimport sys, os\nsys.path.insert(0, os.getcwd())\n"
        "from tests.claims_successor_fixture import invoke\nraise SystemExit(invoke())\n"
    )
    wrapper.chmod(0o700)
    started = time.time_ns()
    driver = command(tmp_path, driver=True)
    assert driver.returncode == 0, driver.stderr + driver.stdout
    path = tmp_path / "integrated/compatibility.json"
    projected = r.load(path)
    assert projected["final_disposition"] == decision
    # Only the operational branch attempts a second, deliberately rejected replay.
    assert r.load(tmp_path / "synthetic-reuse.json") == {
        "wire_sha256": projected["integrated_wire"]["sha256"]
    }
    assert projected["verified_originals"]["measure"]["disposition"] == "open"
    assert projected["d5"] == "deferred" and not projected["gaps"]
    assert projected["pmcp_applicability"]["original_kind_replay_required"]
    timeline = projected["chronology"]["groups"]
    assert [entry["group"] for entry in timeline] == list(r.claims_selectors("final", manifest))
    matrix = next(entry for entry in timeline if entry["group"] == "claims-tools")
    assert set(matrix["witness_ns"]) == r.CLAIMS_MATRIX_WITNESSES
    rows = projected["current_rows"]
    assert [row["protocol"] for row in rows[:2]] == ["2026-07-28", "2025-11-25"]
    assert rows[0]["cases"] == list(r.CLAIMS_DECLARATIONS)
    assert rows[1]["cases"] == ["november_fresh"]
    assert all(row["launch"] and row["capability"] and row["fixture"] for row in rows)
    assert any(row["client"] == "PMCP 3.0.3" for row in rows)
    assert rows[-1]["client"] == "Claude Code 1.2.3"
    assert rows[-1]["tier"] == (
        "native with installed product"
        if decision == "adopt"
        else "native with instrumented backend"
    )
    root = tmp_path / "integrated"
    historical = next(row for row in projected["rows"] if row["case"] == "july-declaration")
    assert historical["intake"] == "open" and historical["date"] == "2026-12-03"
    assert projected["historical_rows"] == r.claims_docs(fx.CHECKOUT)[1]
    lexical = [row for row in rows if row["receipt"].startswith("tools-installed-")]
    assert tuple(row["protocol"] for row in lexical) == fx.PROTOCOLS
    for row in lexical:
        witness = root / row["receipt"]
        assert row["receipt_sha256"] == r.digest(witness)
        assert row["report_sha256"] == projected["reports"]["claims-tools"]
        assert row["wheel_sha256"] == projected["integrated_wire"]["binding"]["wheel_sha256"]
        assert set(row["cases"]) == set(r.load(witness)["cases"])
        assert (
            row["verdict"]
            == "Lexical hit, successful results 1, expected tool errors 1, RPC errors -32602, -32601"
        )
    sdk, raw = [row for row in rows if row["launch"].startswith("Python source child")]
    assert sdk["client"] == "Python ClientSession" and "sibling" in sdk["verdict"]
    assert "Raw legacy Tasks" in raw["client"] and "one indexed file" in raw["verdict"]
    assert (
        sdk["cases"] == raw["cases"] == [r.TESTS["development_wire"]["development_child_identity"]]
    )
    assert sdk["receipt_sha256"] == raw["receipt_sha256"] == projected["reports"]["claims-wire"]
    assert sdk["wheel_sha256"] is raw["wheel_sha256"] is None
    assert [row["protocol"] for row in rows if "reverse retrieval" in row["fixture"]] == list(
        r.LEGACY
    )
    assert [row["protocol"] for row in rows if "sanitized dispatch" in row["verdict"]] == [
        r.PMCP_PROTOCOL,
        r.PMCP_PROTOCOL,
    ]
    assert any("Summary unavailable" in row["verdict"] for row in rows)
    assert rows[-1]["date"] == successor._date(
        projected["successor"]["progress" if decision == "adopt" else "measure"]["collected_ns"]
    )
    note = tmp_path / "synthetic-addendum.md"
    assert not note.exists()
    # The suite cannot produce its own independent runner stamp.
    assert command(tmp_path).returncode != 0
    fx.stamp(tmp_path, "CLAIMS", started, driver.stdout.rstrip())
    r.publish(
        tmp_path / "synthetic-runner.json",
        {
            "schema": "mcp_claims_runner.v2",
            "publication_revision": fx.PUBLICATION,
            "compatibility_sha256": r.digest(path),
            "manifest_sha256": r.digest(tmp_path / "final.json"),
            "verification_sha256": r.digest(tmp_path / "verification/verification.json"),
            "log_sha256": r.digest(tmp_path / "verification/verification.log"),
            "effective_suite_sha256": successor.effective_suite_digest(projected),
        },
    )
    assert command(tmp_path).returncode != 0
    original_note = successor.render_addendum(rows, projected["successor"]["measure"])
    assert hashlib.sha256(original_note).hexdigest() == projected["addendum_sha256"]
    assert b"Python ClientSession" in original_note and b"Raw legacy Tasks" in original_note
    assert b"Claude-shaped" in original_note and b"untested" in original_note
    assert all(case.encode() in original_note for row in rows for case in row["cases"])
    if decision == "adopt":
        assert b"completed in 1450 ms, writer settled in 1300.0 ms" in original_note
        assert b"first at 200 ms" in original_note and b"completed at 1200 ms" in original_note
        assert rows[-1]["verdict"] != rows[-2]["verdict"]
    else:
        assert b"client-progress-delivered.json" not in original_note
    note.write_bytes(original_note)
    verified = command(tmp_path)
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout) == projected
    stamp = tmp_path / "synthetic-runner.json"
    recorded = r.load(stamp)
    fx.replace(stamp, {**recorded, "effective_suite_sha256": "0" * 64})
    assert "claims_integrated_stamp" in command(tmp_path).stderr
    fx.replace(stamp, {**recorded, "publication_revision": fx.REVIEW})
    assert "claims_publication_revision" in command(tmp_path).stderr
    fx.replace(stamp, recorded)
    with pytest.MonkeyPatch.context() as context:
        fx.install_doubles(tmp_path, context)
        check_integrated_chronology(tmp_path)
        for body in (
            "pytest-claims-wire.json",
            "completion-claims-wire.json",
            "compatibility.json",
        ):
            stale = root / body
            stat = stale.stat()
            os.utime(stale, ns=(1, 1))
            with pytest.raises(r.ReceiptError, match="claims_group_chronology"):
                successor.verify_integrated_runner(root, projected)
            os.utime(stale, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        git = r.claims_git

        def changed_product(*args: str) -> bytes:
            if args[:4] == ("diff", "--name-only", fx.REVIEW, fx.PUBLICATION):
                return b"mcp_server/cli/stdio_runner.py"
            return git(*args)

        context.setattr(r, "claims_git", changed_product)
        with pytest.raises(r.ReceiptError, match="claims_publication_candidate"):
            successor.verify_integrated_runner(root, projected)
        context.setattr(r, "claims_git", git)
        successor.verify_integrated_runner(root, projected)
    assert command(tmp_path, fixture=False).returncode != 0
    assert command(tmp_path, driver=True).returncode != 0
    assert manifest["nonce"] == projected["nonce"]
    for name in (
        "integrated/driver.started",
        "verification/verification.log",
        "integrated/completion-claims-wire.json",
        "integrated/tools-installed-2024-11-05.json",
        "integrated/tools-installed-2025-03-26.json",
        "pmcp/evidence/pmcp-after-tasks.json",
        "measure/evidence/client-progress.json",
        "tools/run.json",
    ):
        original = tmp_path / name
        saved = original.with_suffix(".withheld")
        original.rename(saved)
        assert command(tmp_path).returncode != 0, name
        saved.rename(original)
    for mutation in (
        original_note.replace(rows[0]["date"].encode(), b"2000-01-01"),
        original_note.replace(b"tools-installed-2024-11-05.json", b"historical.json"),
        original_note.replace(b"tools.search_code.sync.ready", b"omitted"),
        original_note.replace(b"Python ClientSession", b"PMCP"),
        original_note.replace(b"Raw legacy Tasks", b"July Tasks"),
        original_note.replace(b"index-it-mcp stdio", b"HTTP"),
        original_note.replace(b"empty client capabilities", b"sampling enabled"),
        original_note.replace(b"Cold and ready disposable lexical repository", b"Production"),
        original_note.replace(b"1450 ms" if decision == "adopt" else b"1200 ms", b"3 ms"),
        original_note.replace(b"deferred", b"adopted"),
        original_note + b"Windows qualified\n",
    ):
        assert mutation != original_note
        note.write_bytes(mutation)
        assert "claims_successor_document" in command(tmp_path).stderr
    note.write_bytes(original_note)
    assert json.loads(command(tmp_path).stdout) == projected


def test_candidate_rows_across_midnight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = fx.prepare(tmp_path, False)
    inputs, gaps = read(tmp_path, manifest, monkeypatch)
    assert not gaps
    root = tmp_path / "integrated"
    midnight = int(datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp()) * 10**9
    installed = {"binding": inputs["candidate"], "sha256": "e" * 64, **fx.RUNTIME}
    reports = {}
    for group in (
        "claims-wire",
        "claims-tools",
        "claims-task-races",
        "claims-legacy-storage",
        "claims-measure-storage",
    ):
        monkeypatch.setenv("MCP_PROTOCOL_PYTEST_INVOCATION", group)
        selectors = r.claims_selectors("final", manifest)[group]
        monkeypatch.setattr(sys, "argv", ["python", "-m", "pytest", *r.PYTEST_OPTIONS, *selectors])
        fx.synthetic_group(tmp_path, manifest)
        report = root / f"pytest-{group}.json"
        os.utime(report, ns=(midnight, midnight))
        reports[group] = r.digest(report)

    def project(matrix: list[dict]) -> list[dict]:
        return successor.current_rows(inputs, installed, midnight - 1, root, reports, matrix)

    rows = project(fx.matrix_rows())
    assert all(row["date"] == "2026-12-11" for row in rows if row["receipt"] == "wire.json")
    grouped = [row for row in rows if row["receipt"].startswith(("pytest-", "tools-installed-"))]
    assert grouped and all(row["date"] == "2026-12-12" for row in grouped)
    for field, value in (
        ("evidence_kind", "injected_handler"),
        ("fixture", "historical"),
        ("protocol", "2025-06-18"),
        ("case_id", "other"),
    ):
        matrix = fx.matrix_rows()
        matrix[0][field] = value
        with pytest.raises(r.ReceiptError, match="claims_candidate_matrix"):
            project(matrix)
    for group, field, node, error in (
        (
            "claims-wire",
            "observations",
            r.TESTS["development_wire"]["development_child_identity"],
            "claims_source_smoke",
        ),
        ("claims-task-races", "cases", r._TASKS_DIRECTORY_PAIR, "claims_source_tasks"),
        ("claims-legacy-storage", "cases", r._TASKS_LOCKED_PAIR, "claims_source_tasks"),
    ):
        path = root / f"pytest-{group}.json"
        original = r.load(path)
        altered = r.load(path)
        del altered[field][node]
        fx.replace(path, altered)
        reports[group] = r.digest(path)
        with pytest.raises(r.ReceiptError, match=error):
            project(fx.matrix_rows())
        fx.replace(path, original)
        os.utime(path, ns=(midnight, midnight))
        reports[group] = r.digest(path)
    assert project(fx.matrix_rows()) == rows


def test_versioned_task_collection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from tests.mcp_protocol_case_report import CollectionReport, TasksCaseReport

    historic = {"schema": "mcp_protocol_run.v1"}
    current = {"schema": "mcp_protocol_run.v2", "inventory_revision": r.TASKS_INVENTORY_REVISION}
    earlier = r.tasks_collection_pins(historic)
    latest = r.tasks_collection_pins(current)
    assert set(earlier) == set(latest) == set(r.TASKS_SELECTORS)
    assert {name for name in earlier if earlier[name] != latest[name]} == {
        "task-controls",
        "task-docs",
    }
    assert (
        earlier["task-controls"]
        == "3b53ef3bf086c14195aac1bf5acf6cfd20c51287132756126c324fdbde804b20"
    )
    assert (
        earlier["task-docs"] == "894068e39ae908fcff19c62d8bed22f057bd575f8eebec4d1c5c7478c2e114e6"
    )
    for invalid in (
        {"schema": "mcp_protocol_run.v2"},
        {**current, "inventory_revision": "b" * 40},
        {**current, "schema": "mcp_protocol_run.v1"},
    ):
        with pytest.raises(r.ReceiptError, match="tasks_inventory_version"):
            r.tasks_collection_pins(invalid)

    monkeypatch.setenv("MCP_PROTOCOL_EVIDENCE_ROOT", str(tmp_path))
    name = "pmcp-after-tasks"
    item = SimpleNamespace(nodeid=r.TASKS_SELECTORS[name][0])
    collection = CollectionReport(name)
    execution = TasksCaseReport(name, current)
    execution.pytest_collection_finish(SimpleNamespace(items=[item]))
    with pytest.raises(r.ReceiptError, match="tasks_pytest_collection"):
        execution.pytest_collection_finish(SimpleNamespace(items=[]))
    with pytest.raises(r.ReceiptError, match="collection_inventory"):
        collection.pytest_collection_finish(SimpleNamespace(items=[item, item]))
    with pytest.raises(r.ReceiptError, match="collection_deselected"):
        collection.pytest_deselected([item])

    visited = []

    def collect(argv: list[str], *, env: dict, **kwargs: object) -> SimpleNamespace:
        group = env["MCP_PROTOCOL_PYTEST_INVOCATION"]
        assert env["MCP_PROTOCOL_PHASE"] == "TASKS"
        visited.append(group)
        assert argv == [
            sys.executable,
            "-m",
            "pytest",
            *r.PYTEST_OPTIONS,
            "--collect-only",
            *r.TASKS_SELECTORS[group],
        ]
        r.publish(
            Path(env["MCP_PROTOCOL_COLLECTION"]),
            {
                "group": group,
                "nodes_sha256": latest[group],
            },
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(r.subprocess, "run", collect)
    r.preflight_collections(tmp_path, r.TASKS_SELECTORS, latest)
    assert visited == list(r.TASKS_SELECTORS)
    with pytest.raises(r.ReceiptError, match="collection_drift_task-controls"):
        r.preflight_collections(tmp_path, r.TASKS_SELECTORS, earlier)
    with pytest.raises(r.ReceiptError, match="collection_drift_task-docs"):
        r.preflight_collections(
            tmp_path, r.TASKS_SELECTORS, {**latest, "task-docs": earlier["task-docs"]}
        )
    assert not list(tmp_path.iterdir())


def read(base: Path, manifest: dict, patch: pytest.MonkeyPatch) -> tuple[dict, list]:
    with patch.context() as context:
        fx.install_doubles(base, context)
        gaps = []
        result = successor.read_inputs(
            manifest,
            {"tools": {"archived_full_verifier": {}}},
            {"original_kind_replay_required": True},
            gaps,
        )
        return result, gaps


def reseal(base: Path, kind: str, name: str, value: dict) -> None:
    path = base / kind / name
    fx.replace(path, value)
    review_path = base / "synthetic-review.json"
    review = r.load(review_path)
    review["files"][kind][name] = r.digest(path)
    if kind == "progress" and name in {"native.json", "backend.json", "races.json"}:
        receipt_path = base / "progress/client-progress-delivered.json"
        receipt = r.load(receipt_path)
        receipt[path.stem + "_sha256"] = r.digest(path)
        fx.replace(receipt_path, receipt)
        review["files"][kind][receipt_path.name] = r.digest(receipt_path)
    fx.replace(review_path, review)


@pytest.mark.parametrize(
    ("fault", "rejection"),
    [
        ("offline", "measure_native_kind"),
        ("forged-decline", "measure_native_disposition"),
        ("wrong-approval", "measure_native_authority"),
        ("wrong-scope", "claims_measured_pair"),
        ("wrong-wheel", "claims_review_candidate"),
        ("wrong-inventory", "claims_review_candidate"),
        ("no-trigger", "claims_decline_applicability"),
        ("emitter-on-decline", "claims_decline_applicability"),
        ("bad-log", "claims_historical_runner"),
        ("reversed-runner", "claims_runner_chronology"),
        ("foreign-manifest", "claims_body_digest"),
    ],
)
def test_decline_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, rejection: str
) -> None:
    manifest = fx.prepare(tmp_path, False)
    review_path = tmp_path / "synthetic-review.json"
    review = r.load(review_path)
    client = r.load(tmp_path / "measure/evidence/client-progress.json")
    if fault in {"offline", "forged-decline", "wrong-approval"}:
        if fault == "offline":
            client["evidence_kind"] = "offline_no_version_probe"
        if fault == "forged-decline":
            client["runs"]["baseline"]["native"]["outcome"] = "unobserved"
        if fault == "wrong-approval":
            client["authorization_sha256"] = "1" * 64
        reseal(tmp_path, "measure", "evidence/client-progress.json", client)
    elif fault in {"bad-log", "reversed-runner"}:
        name = "verification/verification.json"
        stamp = r.load(tmp_path / "measure" / name)
        if fault == "bad-log":
            stamp["log_sha256"] = "0" * 64
        else:
            stamp["finished_at"] = stamp["started_at"]
        reseal(tmp_path, "measure", name, stamp)
    elif fault == "foreign-manifest":
        fx.replace(tmp_path / "tools/run.json", client)
    elif fault == "emitter-on-decline":
        with monkeypatch.context() as context:
            fx.install_doubles(tmp_path, context)
            git = r.claims_git
            context.setattr(
                r,
                "claims_git",
                lambda *args: (
                    b"mcp_server/cli/stdio_runner.py"
                    if args[:3] == ("diff", "--name-only", fx.MEASURED) and args[3] != fx.MEASURED
                    else git(*args)
                ),
            )
            with pytest.raises(r.ReceiptError, match=rejection):
                successor.read_inputs(
                    manifest,
                    {"tools": {"archived_full_verifier": {}}},
                    {"original_kind_replay_required": True},
                    [],
                )
        return
    else:
        if fault == "wrong-scope":
            review["scope"]["version"] = "1.2.4"
        if fault == "no-trigger":
            review["reconsider"] = None
        if fault == "wrong-wheel":
            review["candidate"]["wheel_sha256"] = "c" * 64
        if fault == "wrong-inventory":
            review["nodes_sha256"] = "d" * 64
        fx.replace(review_path, review)
    with pytest.raises(r.ReceiptError, match=rejection):
        read(tmp_path, manifest, monkeypatch)


@pytest.mark.parametrize(
    ("fault", "rejection"),
    [
        ("adapter", "claims_delivery_pair"),
        ("wrong-version", "claims_delivery_pair"),
        ("wrong-timeout", "claims_delivery_pair"),
        ("wrong-wheel", "claims_delivery_pair"),
        ("wrong-call", "native_run_binding"),
        ("unobserved-reset", "claims_token_path"),
        ("wrong-storage", "backend_publication"),
        ("no-benefit", "claims_delivered_benefit"),
        ("late-update", "claims_progress_order"),
        ("no-drain", "claims_progress_order"),
        ("missing-race", "claims_progress_inventory"),
        ("missing-queued-work", "claims_progress_order"),
        ("boolean-token", "claims_progress_trace"),
        ("no-rate-limit", "claims_progress_rate"),
        ("stale-race", "claims_progress_identity"),
        ("wrong-selector", "claims_progress_selector"),
        ("premature-delivery", "claims_delivery_chronology"),
    ],
)
def test_adoption_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, rejection: str
) -> None:
    if fault == "unobserved-reset":
        original = fx.arm

        def incomplete(label: str, token: bool) -> dict:
            arm = original(label, token)
            if label == "probe":
                arm["native"]["reset"] = "unobserved"
            return arm

        monkeypatch.setattr(fx, "arm", incomplete)
    manifest = fx.prepare(tmp_path, True)
    directory = tmp_path / "progress"
    backend = r.load(directory / "backend.json")
    native = r.load(directory / "native.json")
    races = r.load(directory / "races.json")
    if fault == "unobserved-reset":
        with pytest.raises(r.ReceiptError, match=rejection):
            read(tmp_path, manifest, monkeypatch)
        return
    elif fault in {"adapter", "wrong-storage", "wrong-wheel"}:
        if fault == "adapter":
            backend["adapter"] = True
        elif fault == "wrong-storage":
            backend["work"]["fresh_generation_sha256"] = "0" * 64
        else:
            backend["binding"]["wheel_sha256"] = "c" * 64
        reseal(tmp_path, "progress", "backend.json", backend)
    elif fault in {"wrong-version", "wrong-timeout", "no-benefit", "wrong-call"}:
        native.update(
            {
                "wrong-version": {"version": "1.2.4"},
                "wrong-timeout": {"effective_timeout_ms": 2000},
                "no-benefit": {"visible": "none"},
                "wrong-call": {"call_sha256": "b" * 64},
            }[fault]
        )
        reseal(tmp_path, "progress", "native.json", native)
    elif fault == "wrong-selector":
        manifest["nodes"]["claims-progress"].pop()
        path = tmp_path / "synthetic-review.json"
        fx.replace(path, {**r.load(path), "nodes_sha256": r.projection_digest(manifest["nodes"])})
    elif fault == "premature-delivery":
        receipt = r.load(directory / "client-progress-delivered.json")
        receipt["collected_ns"] = 1
        reseal(tmp_path, "progress", "client-progress-delivered.json", receipt)
    else:
        observations = races["observations"]
        node = f"{r.CLAIMS_PROGRESS[0]}::test_reindex_cancel_first"
        events = observations[node]["events"]
        if fault == "late-update":
            events.insert(-1, events[0])
        elif fault == "no-drain":
            events.pop()
        elif fault == "missing-race":
            del observations[node]
        elif fault == "missing-queued-work":
            events.pop(4)
        elif fault == "boolean-token":
            observations[node]["token"] = False
        elif fault == "stale-race":
            observations[node]["observation_id"] = "a" * 64
        else:
            sends = observations[node.replace("cancel_first", "backpressure")]["events"]
            sends[4]["ms"] = sends[3]["ms"]
        reseal(tmp_path, "progress", "races.json", races)
    with pytest.raises(r.ReceiptError, match=rejection):
        read(tmp_path, manifest, monkeypatch)


def test_missing_and_open_inputs_have_no_final_credit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = fx.prepare(tmp_path, True)
    for slot in ("progress", "measure", "pmcp", "tools", "review_revision"):
        partial = {**manifest, "successor": {**manifest["successor"], slot: None}}
        result, gaps = read(tmp_path, partial, monkeypatch)
        assert gaps and all(gap["owner"] and gap["next_condition"] for gap in gaps)
        inventory = {"gaps": gaps, "final_disposition": "open"}
        successor.reduce_final(inventory, partial, tmp_path, result, [])
        assert inventory["final_disposition"] == "open"
    # The reviewed inventory cannot substitute for the absent product selector.
    with pytest.raises(r.ReceiptError, match="claims_history_unavailable"):
        evidence.git_json(fx.REVIEW, "successor.json")


def test_successor_custody_is_independent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = fx.prepare(tmp_path, False)
    root = tmp_path / "measure/evidence"
    marker = root / "driver.started"
    times = marker.stat()
    start = r.load(marker)
    reseal(tmp_path, "measure", "evidence/driver.started", {**start, "started_ns": 1})
    # Isolate the declared start time from the independent replay mtime guard.
    os.utime(marker, ns=(times.st_atime_ns, times.st_mtime_ns))
    with pytest.raises(r.ReceiptError, match="measure_original_chronology"):
        read(tmp_path, manifest, monkeypatch)
    with pytest.raises(r.ReceiptError, match="claims_tools_landing_decision"):
        evidence.tools_custody(
            tmp_path / "tools",
            tmp_path / "historical/tools",
            tmp_path / "historical/tools_before",
            {"accepted": True},
        )


def test_measure_reports_must_follow_original_capture_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = fx.prepare(tmp_path, True)
    root = tmp_path / "measure/evidence"
    replay = root / "pytest-measure-storage.json"
    controls = root / "pytest-measure-controls.json"
    docs = root / "pytest-measure-docs.json"
    for path, when in (
        (root / "july-storage.json", 1),
        (root / r.CLIENT_MODE, 1),
        (root / "native-started.json", 1),
        (root / "client-progress.json", 1),
        (tmp_path / "measure/note.md", 1),
        (replay, 1),
        (controls, 1),
        (docs, 1),
        (controls, replay.stat().st_mtime_ns - 1),
        (docs, controls.stat().st_mtime_ns - 1),
        (docs, time.time_ns()),
    ):
        stat = path.stat()
        os.utime(path, ns=(when, when))
        with pytest.raises(r.ReceiptError, match="claims_measure_chronology"):
            read(tmp_path, manifest, monkeypatch)
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    _, gaps = read(tmp_path, manifest, monkeypatch)
    assert not gaps


def test_qualified_wire_control_order_and_precision(tmp_path: Path) -> None:
    start = 1_000_000_000
    end = start + 10_000_000
    capture = {"started_ns": start + 4_000_000, "elapsed_ns": 1_000_000}
    times = {
        "driver.started": start,
        "pytest-development.json": start + 1_000_000,
        "pytest-documentation.json": start + 2_000_000,
        "wire.json": start + 5_000_000,
        # File writes can be finer than the microsecond runner stamp.
        "pytest-controls.json": end + 999,
    }
    for name, when in times.items():
        path = tmp_path / name
        r.publish(path, capture if name == "wire.json" else {})
        os.utime(path, ns=(when, when))
    evidence._wire_chronology(tmp_path, start, end)
    for name, when in (
        ("pytest-development.json", 1),
        ("pytest-documentation.json", times["pytest-development.json"] - 1),
        ("pytest-documentation.json", capture["started_ns"] + 1),
        ("wire.json", times["wire.json"] - 1),
        ("pytest-controls.json", times["wire.json"] - 1),
        ("pytest-controls.json", end + 1000),
    ):
        os.utime(tmp_path / name, ns=(when, when))
        with pytest.raises(r.ReceiptError, match="claims_wire_chronology"):
            evidence._wire_chronology(tmp_path, start, end)
        os.utime(tmp_path / name, ns=(times[name], times[name]))


def test_changed_consumer_requires_real_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = fx.prepare(tmp_path, False)
    base = tmp_path / "pmcp"
    path = base / "evidence/run.json"
    candidate = r.load(Path(manifest["replay"]["manifest"]))
    task = {**candidate, "nonce": "8" * 32, "phase": "TASKS", "schema": "mcp_protocol_run.v2"}
    fx.replace(path, {**task, "wheel_sha256": "9" * 64})
    with pytest.raises(r.ReceiptError, match="claims_pmcp_candidate"):
        evidence.pmcp_checkpoint(base, candidate)
    fx.replace(path, task)

    def reject(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        assert args[2:5] == ["verify-claims-pmcp", "--phase", "TASKS"]
        assert kwargs["env"]["MCP_PROTOCOL_CHECKPOINT"] == "after-tasks"
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(evidence.subprocess, "run", reject)
    with pytest.raises(r.ReceiptError, match="claims_pmcp_checkpoint"):
        evidence.pmcp_checkpoint(base, candidate)

    # Isolate elapsed time after the subprocess and runner have accepted the inputs.
    monkeypatch.setattr(
        evidence.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, 0)
    )
    start = time.time_ns() - 10**9
    end = start + 500_000_000
    monkeypatch.setattr(evidence, "runner", lambda *args, **kwargs: (start, end))
    fx.replace(base / "verification/verification.json", {"suite": {"argv": ["--pmcp-after-tasks"]}})
    root = base / "evidence"
    marker = start + 100_000_000
    written = marker + 200_000_000
    os.utime(root / "driver.started", ns=(marker, marker))
    os.utime(root / "pmcp-after-tasks-pytest.json", ns=(end, end))
    checkpoint = root / "pmcp-after-tasks.json"
    fx.replace(checkpoint, {"elapsed_ns": written - marker})
    os.utime(checkpoint, ns=(written, written))
    assert evidence.pmcp_checkpoint(base, candidate)["completed_ns"] == end
    fx.replace(checkpoint, {"elapsed_ns": written - marker + 1})
    os.utime(checkpoint, ns=(written, written))
    with pytest.raises(r.ReceiptError, match="claims_pmcp_chronology"):
        evidence.pmcp_checkpoint(base, candidate)


def test_unchanged_consumer_cannot_credit_an_extra_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = fx.prepare(tmp_path, False)
    path = tmp_path / "synthetic-review.json"
    review = r.load(path)
    del review["files"]["pmcp"]
    fx.replace(path, review)
    fx.install_doubles(tmp_path, monkeypatch)
    originals = {"tools": {"archived_full_verifier": {}}}
    unchanged = {"original_kind_replay_required": False}
    with pytest.raises(r.ReceiptError, match="claims_unexpected_input"):
        successor.read_inputs(manifest, originals, unchanged, [])
    manifest["successor"]["pmcp"] = None
    gaps = []
    inputs = successor.read_inputs(manifest, originals, unchanged, gaps)
    assert not gaps and "pmcp" not in inputs
    assert inputs["measure"]["scope"]["disposition"] == "decline"
    with pytest.raises(r.ReceiptError, match="claims_required_inputs"):
        successor.read_inputs(manifest, originals, {"original_kind_replay_required": True}, [])


def test_reviewed_publication_requires_exact_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import validate_mcp_measure_note as notes

    root = fx.folder(tmp_path / "evidence")
    manifest = {"schema": "mcp_protocol_run.v2"}
    note = r.measure_note_path
    monkeypatch.setattr(notes, "render", lambda *_: "independent projection")
    path = tmp_path / "note.md"
    path.write_text("independent projection\n")
    path.chmod(0o600)
    notes.validate_snapshot(note(root, manifest), root, manifest)
    path.write_text("independent projection\nExtra support claim.\n")
    with pytest.raises(r.ReceiptError, match="measure_note_projection"):
        notes.validate_snapshot(path, root, manifest)
    assert note(root, {"schema": "mcp_protocol_run.v1"}) == r.MEASURE_NOTE


def test_attempted_fixture_qualification_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = fx.folder(tmp_path / "wire")
    body = fx.folder(base / "evidence")
    fx.folder(base / "verification")
    for name in evidence.RUNNER_FILES | {
        "evidence/run.json",
        "evidence/wire.json",
        "evidence/driver.started",
        *(f"evidence/pytest-{group}.json" for group in r.PYTEST_INVOCATIONS),
    }:
        r.publish(base / name, fx.SYNTHETIC)
    expected = {
        str(file.relative_to(base)): r.digest(file) for file in base.rglob("*") if file.is_file()
    }
    monkeypatch.setattr(
        evidence,
        "git_json",
        lambda *_: {
            "schema": "mcp_qualified_wire.v1",
            "receipts": expected,
        },
    )
    manifest = {"qualified_wire": {"root": str(base), "review_revision": fx.REVIEW}}
    fx.replace(body / "wire.json", {"accepted": True})
    with pytest.raises(r.ReceiptError, match="claims_body_digest"):
        evidence.qualified_wire(manifest, fx.folder(tmp_path / "measure"))


@pytest.mark.parametrize(
    ("field", "bad", "reason"),
    [
        ("verifier_python", None, "verifier_python"),
        ("source_checkout", "relative", "source_path"),
        ("unrecognized", "payload", "manifest_fields"),
    ],
)
def test_original_manifest_contract_survives_reseal(tmp_path, monkeypatch, field, bad, reason):
    manifest = fx.prepare(tmp_path, True)
    name = "evidence/run.json"
    body = r.load(tmp_path / "measure" / name)
    reseal(tmp_path, "measure", name, {**body, field: bad})
    with pytest.raises(r.ReceiptError, match=reason):
        read(tmp_path, manifest, monkeypatch)


def test_baseline_and_probe_must_be_distinct_calls(tmp_path, monkeypatch):
    original = fx.arm

    def reused_call(label, token):
        observation = original(label, token)
        if label == "probe":
            for side in ("work", "native"):
                observation[side]["call_sha256"] = original("baseline", True)["work"]["call_sha256"]
        return observation

    monkeypatch.setattr(fx, "arm", reused_call)
    with pytest.raises(r.ReceiptError, match="native_call_reused"):
        manifest = fx.prepare(tmp_path, True)
        read(tmp_path, manifest, monkeypatch)


def test_delivery_needs_elapsed_time_after_measurement(tmp_path, monkeypatch):
    manifest = fx.prepare(tmp_path, True)
    name = "client-progress-delivered.json"
    receipt = r.load(tmp_path / "progress" / name)
    _, receipt["collected_ns"] = evidence.runner(tmp_path / "measure", "MEASURE")
    reseal(tmp_path, "progress", name, receipt)
    with pytest.raises(r.ReceiptError, match="claims_delivery_chronology"):
        read(tmp_path, manifest, monkeypatch)


@pytest.mark.parametrize("update_ms", [200, 2000, 5000, 5900])
def test_deadline_resets_must_cover_the_entire_call(tmp_path, monkeypatch, update_ms):
    original = fx.arm

    def timed(label, token):
        obs = original(label, token)
        if label == "baseline":
            obs["native"].update(outcome="timeout", elapsed_ms=5000)
        elif label in {"probe", "delivered"}:
            native = obs["native"]
            native.update(elapsed_ms=6000, reset="observed", visible="none")
            sent = native["started_ns"] + (2000 if label == "probe" else update_ms) * 10**6
            obs["work"]["writer_settled_ns"] = native["started_ns"] + 5950 * 10**6
            obs["work"]["updates"][0]["sent_ns"] = sent
            native["events"][0].update(
                kind="reset", observed_ns=sent, deadline_ns=sent + 5000 * 10**6
            )
        return obs

    monkeypatch.setattr(fx, "arm", timed)
    manifest = fx.prepare(tmp_path, True)
    if update_ms == 2000:
        inputs, gaps = read(tmp_path, manifest, monkeypatch)
        assert not gaps and inputs["progress"]["benefit"] == "native_deadline_mitigation"
    else:
        with pytest.raises(r.ReceiptError, match="claims_progress_deadline"):
            read(tmp_path, manifest, monkeypatch)


def test_product_delivery_cannot_reuse_measurement_authority(tmp_path, monkeypatch):
    manifest = fx.prepare(tmp_path, True)
    run = r.load(tmp_path / "progress/run.json")
    auth = r.load(tmp_path / "measure/evidence/native-authorization.json")
    reseal(tmp_path, "progress", "native-authorization.json", auth)
    run["authorization_sha256"] = r.digest(tmp_path / "progress/native-authorization.json")
    reseal(tmp_path, "progress", "run.json", run)
    with pytest.raises(r.ReceiptError, match="claims_progress_authority"):
        read(tmp_path, manifest, monkeypatch)


def test_tasks_storage_ids_distinguish_roles_across_cases():
    observation = {"observation_ids": {"writer": "a" * 64, "retrieval": "b" * 64}}
    with pytest.raises(r.ReceiptError, match="tasks_observation_ids"):
        r.verify_task_observation_ids({"sqlite-locked": observation, "writer-busy": observation})


@pytest.mark.parametrize("phase", ["TASKS", "CLAIMS"])
def test_reject_over_budget_runner(tmp_path, phase):
    fx.stamp(tmp_path, phase, time.time_ns() - 3600 * 10**9)
    with pytest.raises(r.ReceiptError, match="claims_runner_budget"):
        evidence.runner(tmp_path, phase)
