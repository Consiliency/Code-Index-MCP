"""Independent controls for protocol receipt verifiers."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import protocol_receipts as receipts
from tests import mcp_protocol_case_report


@pytest.mark.parametrize(
    "fault", ["missing-node", "skipped-node", "wrong-wheel", "missing-witness"]
)
def test_tasks_installed_matrix_verifier_rejects_incomplete_replay(tmp_path, fault):
    root = tmp_path.resolve()
    root.chmod(0o700)
    manifest_path = root / "manifest.json"
    manifest = {
        field: "a" * 64
        for field in (
            "phase",
            "nonce",
            "owner",
            "verifier_revision",
            "source_revision",
            "lock_sha256",
            "fixture_sha256",
            "config_sha256",
            "wheel_sha256",
            "platform",
        )
    }
    receipts.publish(manifest_path, manifest)
    name = "installed-tools-matrix"
    required = receipts.tasks_matrix_nodes()
    witness_hashes = {}
    for node in required:
        if filename := receipts.TOOLS_NODE_WITNESSES.get(node):
            evidence = root / filename
            receipts.publish(evidence, {"fixture": True})
            witness_hashes[filename] = receipts.digest(evidence)
    suite = {
        "schema": "mcp_protocol_tasks_pytest.v1",
        "manifest_sha256": receipts.digest(manifest_path),
        "binding": receipts.binding(manifest),
        "invocation": name,
        "exit_status": 0,
        "collected": sorted(required),
        "cases": {
            node: {"setup": "passed", "call": "passed", "teardown": "passed"} for node in required
        },
        "witness_sha256": witness_hashes,
        "observations": {},
    }
    report = root / f"{name}-pytest.json"
    receipts.publish(report, suite)
    assert receipts.verify_tasks_collection(root, manifest_path, manifest, name) == suite
    node = suite["collected"][0]
    if fault == "missing-node":
        suite["cases"].pop(node)
    elif fault == "skipped-node":
        suite["cases"][node]["call"] = "skipped"
    elif fault == "wrong-wheel":
        suite["binding"]["wheel_sha256"] = "b" * 64
    else:
        suite["witness_sha256"].pop(next(iter(witness_hashes)))
    report.unlink()
    receipts.publish(report, suite)
    with pytest.raises(receipts.ReceiptError, match="tasks_pytest"):
        receipts.verify_tasks_collection(root, manifest_path, manifest, name)


@pytest.mark.parametrize("name", ["task-races", "legacy-storage"])
def test_tasks_observation_verifier_rejects_altered_schedule(name):
    for node, original in receipts.TASKS_OBSERVATIONS[name].items():
        roles = receipts.tasks_observation_roles(node)
        if roles:
            original = {
                **original,
                "observation_ids": {role: f"fixture:{role}" for role in roles},
            }
        if node == receipts._TASK_CLEANUP_NODE:
            published = ["b" * 32, True]
            original = {
                **original,
                "before": ["a" * 32, False],
                "at_cleanup": published,
                "after": published,
            }
        if node.startswith(receipts._TASK_WRITER_PREFIX):
            waiting = node.endswith("[waiting-writer]")
            scope = "first" if waiting else "second"
            progress = {
                "state_sha256": "a" * 64,
                "temporary_sha256": None,
                "last_completed_path": f"{scope}/left/marker.py",
                "remaining_paths": [f"{scope}/right/marker.py"],
            }
            original = {
                **original,
                "checkpoints": [
                    progress,
                    progress,
                    (
                        progress
                        if waiting
                        else {
                            "state_sha256": None,
                            "temporary_sha256": None,
                            "last_completed_path": None,
                            "remaining_paths": [],
                        }
                    ),
                ],
                "generations": ["a" * 32, "a" * 32] if waiting else [None, "a" * 32, "b" * 32],
            }
        receipts.verify_tasks_observation(node, original)
        for key, value in original.items():
            invalid = False if value is True else "wrong"
            with pytest.raises(
                receipts.ReceiptError, match="tasks_(observation|checkpoint|cleanup)"
            ):
                receipts.verify_tasks_observation(node, {**original, key: invalid})


@pytest.mark.parametrize(
    "case_id,result,structured,is_error,code,outcome",
    [
        ("tools.reindex.sync.file", True, True, False, None, {"payload": {}, "text_matches": True}),
        (
            "tools.reindex.sync.file_failed",
            True,
            True,
            True,
            None,
            {"payload": {}, "text_matches": True},
        ),
        (
            "tools.reindex.sync.invalid_argument",
            True,
            False,
            True,
            None,
            {"text": "Input validation error"},
        ),
        ("tools.reindex.task.file_admission", True, False, None, None, {}),
        ("tools.unknown_method.sync.unknown", False, False, None, -32601, {}),
        (
            "tools.unknown_name.sync.handshake_required",
            True,
            True,
            True,
            None,
            {"denial_payload": {}, "text_matches": True},
        ),
    ],
    ids=["success", "tool-error", "text-error", "admission", "rpc-fault", "denial"],
)
def test_tools_case_envelope_rejects_contradictory_reply_fields(
    case_id,
    result,
    structured,
    is_error,
    code,
    outcome,
):
    case = {
        "result_present": result,
        "structured_present": structured,
        "is_error": is_error,
        "rpc_error_code": code,
        **outcome,
    }
    receipts.verify_tools_case_envelope(case_id, case)
    for change in (
        {"result_present": not result},
        {"structured_present": not structured},
        {"rpc_error_code": -32602},
        {"payload": None},
    ):
        with pytest.raises(receipts.ReceiptError, match="^tools_case_envelope$"):
            receipts.verify_tools_case_envelope(case_id, {**case, **change})
    for field in ("result_present", "structured_present", "rpc_error_code"):
        missing = {name: value for name, value in case.items() if name != field}
        with pytest.raises(receipts.ReceiptError, match="^tools_case_envelope$"):
            receipts.verify_tools_case_envelope(case_id, missing)


def test_tools_reporter_retains_only_failed_node_digest_and_phase(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    manifest = tmp_path / "manifest.json"
    receipts.publish(manifest, {})
    monkeypatch.setenv("MCP_PROTOCOL_EVIDENCE_ROOT", str(tmp_path))
    monkeypatch.setenv("MCP_TOOLS_RUN_MANIFEST", str(manifest))
    monkeypatch.setattr(
        mcp_protocol_case_report, "tools_verifier_binding", lambda: {"revision": "fixture"}
    )
    reporter = mcp_protocol_case_report.ToolsCaseReport()
    node = "tests/test_mcp_protocol_receipts.py::test_fixture_failure"
    reporter.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid=node,
            failed=True,
            when="call",
            longrepr=SimpleNamespace(
                reprcrash=SimpleNamespace(
                    lineno=42,
                    message="WIRE_PRIVATE_DIAGNOSTIC_SENTINEL",
                )
            ),
        )
    )
    reporter.pytest_sessionfinish(None, 1)
    report = receipts.load(tmp_path / "tools-unexpected-failures.json")
    assert report == {
        "schema": "mcp_protocol_tools_failure_index.v1",
        "binding": {"revision": "fixture"},
        "failed": {receipts.projection_digest(node): {"call": 42}},
    }


def test_tools_supplement_accepts_an_independently_measured_gateway(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    root.chmod(0o700)
    launcher = root / "pmcp"
    launcher.write_text("independent launcher")
    launcher.chmod(0o700)
    wheel = root / "pmcp.whl"
    wheel.write_bytes(b"gateway wheel fixture")
    wheel.chmod(0o600)
    expected = {
        "gateway_wheel_sha256": receipts.digest(wheel),
        "gateway_entrypoint_sha256": "a" * 64,
        "gateway_dependencies_sha256": "b" * 64,
        "wheel_sha256": "c" * 64,
    }
    manifest = root / "manifest.json"
    comparison = {"candidate_wheel_sha256": expected["wheel_sha256"]}
    receipts.publish(root / "pmcp-supplement-comparison.json", comparison)
    after_path = root / "pmcp-supplement-after-tools.json"
    receipts.publish(after_path, {"checkpoint": "after-tools"})
    monkeypatch.setattr(receipts, "admit_tools_run", lambda *args: ({}, {}, expected))
    monkeypatch.setattr(receipts, "tools_verifier_binding", lambda: {"revision": "fixture"})
    monkeypatch.setattr(
        receipts, "pmcp_dependency_digest", lambda *args: expected["gateway_dependencies_sha256"]
    )
    observed = []

    collector = "fixture"

    def compare(before, after, admitted, *, collector_revision):
        assert before.parent == after.parent == root and collector_revision == collector
        observed.append(admitted)
        return comparison

    monkeypatch.setattr(receipts, "verify_pmcp_supplement_pair", compare)
    assert receipts.verify_tools_run_supplement(manifest, root) == comparison
    assert observed.pop() == expected
    assert (
        receipts.verify_tools_run_supplement(
            manifest, root, gateway_executable=launcher, gateway_wheel=wheel
        )
        == comparison
    )
    assert observed.pop() == {**expected, "gateway_entrypoint_sha256": receipts.digest(launcher)}
    monkeypatch.setattr(receipts, "TOOLS_ARCHIVED_SUPPLEMENT_SHA256", receipts.digest(after_path))
    collector = receipts.TOOLS_ARCHIVED_SUPPLEMENT_COLLECTOR
    assert receipts.verify_tools_run_supplement(manifest, root) == comparison
    assert observed.pop() == {
        **expected,
        "gateway_entrypoint_sha256": receipts.TOOLS_ARCHIVED_SUPPLEMENT_ENTRYPOINT_SHA256,
    }
    after_path.write_text('{"checkpoint":"after-tools"}\n')
    assert receipts.digest(after_path) != receipts.TOOLS_ARCHIVED_SUPPLEMENT_SHA256
    collector = "fixture"
    assert receipts.verify_tools_run_supplement(manifest, root) == comparison
    assert observed.pop() == expected
    with pytest.raises(receipts.ReceiptError, match="^tools_supplement_gateway_inputs$"):
        receipts.verify_tools_run_supplement(manifest, root, gateway_executable=launcher)
    monkeypatch.setattr(receipts, "pmcp_dependency_digest", lambda *args: "d" * 64)
    with pytest.raises(receipts.ReceiptError, match="^tools_supplement_gateway_dependencies$"):
        receipts.verify_tools_run_supplement(
            manifest, root, gateway_executable=launcher, gateway_wheel=wheel
        )
    wheel.write_bytes(b"different gateway wheel")
    with pytest.raises(receipts.ReceiptError, match="^tools_supplement_gateway_wheel$"):
        receipts.verify_tools_run_supplement(
            manifest, root, gateway_executable=launcher, gateway_wheel=wheel
        )
    assert not observed


def test_tools_full_projection_requires_the_same_admitted_candidate(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    selected = {"scope": "selected_suite", "wheel_sha256": "a" * 64, "source_revision": "b" * 40}
    comparison = {
        "candidate_wheel_sha256": selected["wheel_sha256"],
        "candidate_source_revision": selected["source_revision"],
        "candidate_sha256": "c" * 64,
        "baseline_sha256": "d" * 64,
    }
    comparison_path = tmp_path / "pmcp-supplement-comparison.json"
    receipts.publish(comparison_path, comparison)
    monkeypatch.setattr(receipts, "verify_tools_run", lambda *args: selected)
    monkeypatch.setattr(receipts, "verify_tools_run_supplement", lambda *args, **kwargs: comparison)
    manifest = tmp_path / "manifest.json"
    assert receipts.verify_tools_full(manifest, tmp_path) == {
        **selected,
        "scope": "full_suite",
        "pmcp_retrospective_baseline_sha256": comparison["baseline_sha256"],
        "pmcp_supplement_candidate_sha256": comparison["candidate_sha256"],
        "pmcp_supplement_comparison_sha256": receipts.digest(comparison_path),
    }
    comparison["candidate_wheel_sha256"] = "e" * 64
    with pytest.raises(receipts.ReceiptError, match="^tools_full_candidate_identity$"):
        receipts.verify_tools_full(manifest, tmp_path)


def test_tools_catalog_rejects_blanket_schema_at_the_observation_predicate():
    from mcp_server.cli.stdio_runner import _build_tool_list

    name = "search_code"
    tool = next(item for item in _build_tool_list() if item.name == name)
    observation = {"results": [{"file": "fixture.py"}]}
    malformed = ({}, {"results": "not a result list"})
    receipts.verify_tools_output_schema(tool.output_schema, observation, malformed=malformed)
    with pytest.raises(receipts.ReceiptError, match="^tools_blanket_schema$"):
        receipts.verify_tools_output_schema({"type": "object"}, observation, malformed=malformed)


def test_pmcp_checker_rejects_relabeling_and_missing_observations(tmp_path):
    root = tmp_path / "receipts"
    root.mkdir(mode=0o700)
    identity = {
        "source_revision": "a" * 40,
        "lock_sha256": "b" * 64,
        "wheel_sha256": "c" * 64,
        "gateway_wheel_sha256": "d" * 64,
        "gateway_entrypoint_sha256": "e" * 64,
        "config_sha256": receipts.pmcp_configuration_digest(),
    }
    success = {"rpc_code": None, "tool_error": False, "protocol": None}
    empty = {"rpc_code": None, "tool_error": None, "protocol": None}
    wrappers = {
        "catalog": "catalog_search",
        "describe": "describe",
        "ordinary": "invoke",
        "unknown_tool": "invoke",
        "invalid_args": "invoke",
        "forbidden_task": "invoke",
        "invalid_cursor": "tasks_list",
        "unknown_get": "tasks_get",
        "unknown_result": "tasks_result",
        "unknown_cancel": "tasks_cancel",
        "later": "invoke",
    }

    def session(gated):
        cases = {
            key: {"wrapper": f"gateway.{wrapper}", "ok": False, "envelope": success, "backend": []}
            for key, wrapper in wrappers.items()
        }
        if gated:
            for label, wrapper in (
                ("locked", "tasks_list"),
                ("still_locked", "tasks_list"),
                ("wrong_secret", "invoke"),
                ("authorized", "invoke"),
            ):
                cases[label] = {
                    "wrapper": f"gateway.{wrapper}",
                    "ok": True,
                    "envelope": success,
                    "backend": [],
                }
        for label in ("ordinary", "later"):
            cases[label].update(
                ok=True, backend=[{"method": "tools/call", "tool": "list_plugins", **success}]
            )
        for label, method, code in (
            ("invalid_cursor", "tasks/list", 0),
            ("unknown_get", "tasks/get", -32602),
            ("unknown_result", "tasks/result", -32602),
        ):
            cases[label]["backend"] = [{"method": method, "tool": None, **empty, "rpc_code": code}]
        if gated:
            for label in ("locked", "still_locked"):
                cases[label]["backend"] = [{"method": "tasks/list", "tool": None, **empty}]
            for label in ("wrong_secret", "authorized"):
                cases[label]["backend"] = [
                    {
                        "method": "tools/call",
                        "tool": "handshake",
                        **success,
                        "tool_error": label == "wrong_secret",
                    }
                ]
        return {
            "gateway_protocol": "2025-11-25",
            "backend_protocol": "2025-11-25",
            "direct_unknown_tool": {**empty, "tool_error": True},
            "direct_unknown_method": {**empty, "rpc_code": -32601},
            "cases": cases,
        }

    good = {
        "schema": "mcp_protocol_pmcp.v1",
        "checkpoint": "before",
        "gateway_version": "3.0.3",
        "nonce": "f" * 32,
        "owner": 1000,
        "elapsed_ns": 1,
        "sessions": {"open": session(False), "gated": session(True)},
        **identity,
    }

    def run(payload, name):
        path = root / f"{name}.json"
        receipts.publish(
            path, {**payload, "projection_sha256": receipts.projection_digest(payload)}
        )
        return receipts.verify_pmcp_checkpoint(path, identity, "before")

    assert run(good, "untouched")["checkpoint"] == "before"
    changed = copy.deepcopy(good)
    changed["sessions"]["open"]["cases"]["unknown_tool"]["backend"] = copy.deepcopy(
        changed["sessions"]["open"]["cases"]["ordinary"]["backend"]
    )
    with pytest.raises(receipts.ReceiptError, match="^pmcp_backend_outcome$"):
        run(changed, "forged-forwarding")
    for label in ("authorized", "unknown_get", "unknown_result"):
        changed = copy.deepcopy(good)
        changed["sessions"]["gated"]["cases"][label]["backend"] = []
        with pytest.raises(receipts.ReceiptError, match="^pmcp_backend_outcome$"):
            run(changed, f"missing-{label}-response")
    changed = copy.deepcopy(good)
    changed["sessions"]["gated"]["cases"]["invalid_args"]["ok"] = True
    with pytest.raises(receipts.ReceiptError, match="^pmcp_wrapper_outcome$"):
        run(changed, "invalid-arguments-drift")
    changed = copy.deepcopy(good)
    del changed["sessions"]["gated"]["cases"]["locked"]
    with pytest.raises(receipts.ReceiptError, match="^pmcp_cases$"):
        run(changed, "missing-case")
    for key in ("source_revision", "wheel_sha256", "gateway_wheel_sha256", "config_sha256"):
        changed = {**good, key: "0" * len(identity[key])}
        with pytest.raises(receipts.ReceiptError, match="^pmcp_identity$"):
            run(changed, key)
    changed = copy.deepcopy(good)
    changed["sessions"]["open"]["cases"]["ordinary"]["backend"][0]["private_key"] = "sentinel"
    with pytest.raises(receipts.ReceiptError, match="^pmcp_frame$"):
        run(changed, "contaminated")


def test_tools_witness_inventory_distinguishes_packaged_and_injected_observations():
    catalog = receipts.outcome_contract("TOOLS", "tools_list", "sync", "catalog")
    assert receipts.outcome_id("TOOLS", "tools_list", "sync", "catalog") == (
        "tools.tools_list.sync.catalog"
    )
    assert catalog["required_kinds"] == ("packaged_stdio",)
    assert catalog["envelope"] == "rpc_result"

    operation = "write_summaries"
    outcome = "overwrite"
    contract = receipts.outcome_contract("TOOLS", operation, "sync", outcome)
    context = receipts.OutcomeContext(
        "candidate", "overwrite", 1, "request-1", "after-tools", "2025-11-25", "indexed"
    )
    components = ("LazyChunkWriter",)
    writer = receipts.OutcomeWitness(
        "injected_handler", context, "TOOLS", operation, "sync", outcome, components
    )
    storage = receipts.OutcomeWitness(
        "independent_storage", context, "TOOLS", operation, "sync", outcome
    )
    bindings = {"injected_handler": "writer", "independent_storage": "storage"}

    def verify(witness):
        receipts.verify_outcome_links(
            "TOOLS",
            operation,
            "sync",
            outcome,
            contract["criterion"],
            contract["envelope"],
            bindings,
            {"writer": witness, "storage": storage},
            context,
            injected_components=components,
        )

    verify(writer)
    with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
        verify(replace(writer, kind="packaged_stdio"))


def test_tools_pmcp_correlation_requires_independent_ingress_and_egress():
    task = {**dict.fromkeys(receipts.PMCP_TASK_FLAGS, False), "task_status": None}
    envelope = {"rpc_code": None, "tool_error": False, "protocol": None}
    sent = {
        "event": "ingress",
        "request": 3,
        "method": "tools/call",
        "tool": "list_plugins",
        "task_mode": False,
        "task_origin": None,
        "barrier": False,
    }
    received = {"event": "egress", "request": 3, **envelope, **task}
    session = {
        "installed_startup_verified": True,
        "cases": {
            "ordinary": {"backend": [{"method": "tools/call", "tool": "list_plugins", **envelope}]},
            "invalid_args": {"backend": []},
        },
        "correlation": {
            "ordinary": {
                "gateway_request": 3,
                "disposition": "forwarded",
                "gateway": task,
                "usable_result": True,
                "events": [sent, received],
            },
            "invalid_args": {
                "gateway_request": 4,
                "disposition": "local",
                "gateway": task,
                "usable_result": False,
                "events": [],
            },
        },
    }
    receipts.verify_pmcp_correlation(session)
    for event in (sent, received):
        changed = copy.deepcopy(session)
        changed["correlation"]["ordinary"]["events"] = [event]
        with pytest.raises(receipts.ReceiptError, match="^pmcp_ingress_egress$"):
            receipts.verify_pmcp_correlation(changed)
    changed = copy.deepcopy(session)
    changed["correlation"]["invalid_args"]["events"] = [sent]
    with pytest.raises(receipts.ReceiptError, match="^pmcp_ingress_egress$"):
        receipts.verify_pmcp_correlation(changed)


@pytest.mark.parametrize(
    ("path", "root_limits", "child_limits", "expected_error"),
    [
        ("/", ("4294967296", "200000 100000"), None, None),
        ("/child", ("4294967296", "200000 100000"), ("max", "max 100000"), None),
        ("/child", (None, None), ("4294967296", "200000 100000"), None),
        ("/child", (None, "200000 100000"), ("4294967296", "max 100000"), None),
        ("/", ("max", "200000 100000"), None, "measure_memory_limit"),
        ("/", ("4294967296", "300000 100000"), None, "measure_cpu_limit"),
        ("/", (None, None), None, "measure_memory_limit"),
    ],
)
def test_measure_cgroup_limits(tmp_path, path, root_limits, child_limits, expected_error) -> None:
    membership = tmp_path / "cgroup"
    membership.write_text(f"0::{path}\n")
    mount = tmp_path / "mount"
    for directory, limits in ((mount, root_limits), (mount / "child", child_limits)):
        if limits is None:
            continue
        directory.mkdir()
        for name, value in zip(("memory.max", "cpu.max"), limits, strict=True):
            if value is not None:
                (directory / name).write_text(value)

    if expected_error is None:
        receipts.verify_measure_resources(membership=membership, mount=mount)
    else:
        with pytest.raises(receipts.ReceiptError, match=f"^{expected_error}$"):
            receipts.verify_measure_resources(membership=membership, mount=mount)


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("active_cancel", False, "measure_cancel_activity"),
        ("target_responses", 1, "measure_responses"),
        ("fences", [{"pid": 100, "batch_digest": "b" * 64}], "measure_fence_attribution"),
        ("target_at_barrier", 1, "measure_prior_batch"),
        ("target_at_drain", 1, "measure_batch_atomicity"),
        ("earlier_rows", 0, "measure_nonempty_batches"),
        ("batch_digests", ["a" * 64] * 3, "measure_batch_attribution"),
        ("reader_ids", ["a" * 32] * 3, "measure_readers"),
    ],
    ids=(
        "activity",
        "responses",
        "fence",
        "prior_batch",
        "atomicity",
        "empty_batch",
        "attribution",
        "readers",
    ),
)
def test_measure_summary_controls(field, value, code) -> None:
    node = (
        "tests/test_mcp_sync_cancellation.py::"
        "test_summary_batch_cancellation[provider_pending-cancel]"
    )
    observation = {
        "request_id": 10,
        "active_cancel": True,
        "drained": True,
        "token_kind": "str",
        "token_zero": False,
        "target_responses": 0,
        "kind": "instrumented_writer",
        "injections": receipts.MEASURE_INJECTIONS["summary"],
        "unrelated_responses": [1, 1, 1],
        "related_notifications": 0,
        "fixture_rows": 1,
        "earlier_rows": 2,
        "target_rows": 3,
        "target_at_barrier": 0,
        "target_at_drain": 0,
        "earlier_at_drain": 2,
        "writer_pid": 100,
        "fences": [{"pid": 101, "batch_digest": "b" * 64}],
        "provider_pid": 102,
        "acquired_pid": 103,
        "batch_digests": ["a" * 64, "b" * 64, "c" * 64],
        "reader_ids": ["a" * 32, "b" * 32, "c" * 32],
    }
    receipts.verify_measure_case(node, observation)
    receipts.verify_measure_case(
        node,
        {
            **observation,
            "target_at_drain": 3,
            "fences": [*observation["fences"], {"pid": 104, "batch_digest": "c" * 64}],
        },
    )
    with pytest.raises(receipts.ReceiptError, match=f"^{code}$"):
        receipts.verify_measure_case(node, {**observation, field: value})


def _measure_manifest() -> dict:
    return {
        "phase": "MEASURE",
        "nonce": "a" * 32,
        "owner": os.getuid(),
        "verifier_revision": "a" * 40,
        "source_revision": "b" * 40,
        "lock_sha256": "a" * 64,
        "fixture_sha256": "b" * 64,
        "config_sha256": "c" * 64,
        "wheel_sha256": "d" * 64,
        "platform": ["Linux", "x86_64"],
        "measure": {
            "client": "Claude Code",
            "reference": "Consiliency/Code-Index-MCP",
            "operation": "whole_repository_reindex",
            "authority": {"client_usd": 0, "indexer_usd": 0, "native_invocation": False},
        },
    }


def test_measure_integrated_custody(tmp_path) -> None:
    tmp_path.chmod(0o700)
    manifest = _measure_manifest()
    original = {"captured_ns": time.time_ns()}
    receipts.publish(tmp_path / "storage.started", {})
    receipts.publish(tmp_path / "july-storage.json", original)
    client_path = tmp_path / "client-progress.json"
    client = {"collected_ns": time.time_ns()}
    receipts.publish(client_path, client)
    note = tmp_path / "note"
    note.write_text("Fixture note")
    receipts.start_measure(tmp_path, manifest, note)
    replay = {"captured_ns": time.time_ns()}
    receipts.verify_measure_custody(tmp_path, manifest, note, original, client, replay)
    with pytest.raises(receipts.ReceiptError, match="stale_destination"):
        receipts.start_measure(tmp_path, manifest, note)
    with pytest.raises(receipts.ReceiptError, match="measure_original_chronology"):
        receipts.verify_measure_custody(
            tmp_path,
            manifest,
            note,
            original,
            {"collected_ns": replay["captured_ns"] + 1},
            replay,
        )
    note.write_text("Changed fixture note")
    with pytest.raises(receipts.ReceiptError, match="measure_start_inputs"):
        receipts.verify_measure_custody(tmp_path, manifest, note, original, client, replay)
    (tmp_path / "driver.started").unlink()
    client_path.unlink()
    receipts.start_measure(tmp_path, manifest, note)
    receipts.publish(client_path, client)
    replay["captured_ns"] = time.time_ns()
    with pytest.raises(receipts.ReceiptError, match="measure_start_inputs"):
        receipts.verify_measure_custody(tmp_path, manifest, note, original, client, replay)


def test_measure_control_inventory(tmp_path) -> None:
    tmp_path.chmod(0o700)
    manifest = _measure_manifest()
    reports = {}
    for name in receipts.MEASURE_CONTROL_GROUPS:
        reports[name] = {
            "schema": "mcp_protocol_measure_controls.v1",
            "binding": receipts.binding(manifest),
            "invocation": name,
            "exit_status": 0,
            "cases": {
                node: {"setup": "passed", "call": "passed", "teardown": "passed"}
                for node in receipts.measure_control_nodes(name)
            },
        }
        receipts.publish(tmp_path / f"pytest-{name}.json", reports[name])
    receipts.verify_measure_controls(tmp_path, manifest)
    for name, report in reports.items():
        path = tmp_path / f"pytest-{name}.json"
        for outcomes in ("skipped", "xfail", "missing_teardown"):
            mutated = copy.deepcopy(report)
            case = next(iter(mutated["cases"].values()))
            if outcomes == "missing_teardown":
                del case["teardown"]
            else:
                case["call"] = outcomes
            path.unlink()
            receipts.publish(path, mutated)
            with pytest.raises(receipts.ReceiptError, match="measure_control_outcomes"):
                receipts.verify_measure_controls(tmp_path, manifest)
        path.unlink()
        receipts.publish(path, report)


def test_measure_native_original(tmp_path, monkeypatch) -> None:
    from scripts import collect_mcp_client_progress as collector

    tmp_path.chmod(0o700)
    manifest = _measure_manifest()
    storage = {"captured_ns": time.time_ns()}
    storage_path = tmp_path / "july-storage.json"
    receipts.publish(storage_path, storage)
    monkeypatch.setattr(receipts, "read_measure_storage", lambda *a, **k: storage)
    auth_path = tmp_path / "native-authorization.json"
    executable = str(Path(sys.executable).resolve())
    auth = {
        "schema": "mcp_measure_native_authorization.v1",
        "binding": receipts.binding(manifest),
        "approval": "a" * 64,
        "model_authority": "approved_subscription_fixture_only",
        "client": executable,
        "observer": executable,
        "client_argv": [],
        "client_sha256": receipts.digest(Path(executable)),
        "observer_sha256": receipts.digest(Path(executable)),
        "client_usd": 0,
        "indexer_usd": 0,
        "version": "2.1.331",
        "launcher_sha256": receipts.digest(collector.LAUNCHER),
    }
    receipts.publish(auth_path, auth)
    receipts.publish(
        tmp_path / "native-started.json",
        {
            "binding": receipts.binding(manifest),
            "started_ns": time.time_ns(),
            "authorization_sha256": receipts.digest(auth_path),
            "storage_sha256": receipts.digest(storage_path),
        },
    )
    value = {
        "schema": "mcp_protocol_client_progress.v2",
        "binding": receipts.binding(manifest),
        "storage_sha256": receipts.digest(storage_path),
        "collected_ns": time.time_ns(),
        **{key: manifest["measure"][key] for key in ("client", "reference", "operation")},
        "version": "2.1.331",
        "evidence_kind": "native_feasibility_attempt",
        "authorization_sha256": receipts.digest(auth_path),
        "launcher_sha256": auth["launcher_sha256"],
        "runs": {},
        "disposition": "open",
        "reason": "native_run_interrupted",
        "owner": "MEASURE implementation lead",
        "next_condition": collector.MISSING["native_run_interrupted"],
    }
    path = tmp_path / "client-progress.json"
    receipts.publish(path, value)
    assert receipts.read_client_original(tmp_path, manifest)["disposition"] == "open"
    for changes, error in (
        ({"evidence_kind": "offline_fixture"}, "measure_native_kind"),
        ({"disposition": "decline"}, "measure_native_disposition"),
        ({"collected_ns": time.time_ns() + 10**12}, "measure_client_storage_link"),
    ):
        path.unlink()
        receipts.publish(path, {**value, **changes})
        with pytest.raises(receipts.ReceiptError, match=error):
            receipts.read_client_original(tmp_path, manifest)

    fixture = "e" * 64
    monkeypatch.setattr(collector, "fixture_identity", lambda _: (fixture, "f" * 64))
    cheap = {
        "arm": "suppressed",
        "arm_id": "a" * 64,
        "fixture": fixture,
        "july_discovery": True,
        "july_status": True,
        "legacy": False,
        "work": None,
        "client_projection": collector.CLIENT_PROJECTION,
        "native": {
            "schema": "mcp_measure_native_observer.v2",
            "arm_id": "a" * 64,
            "call_sha256": None,
            "version": value["version"],
            "call_ordinal": 1,
            "default_timeout_ms": 1000,
            "effective_timeout_ms": 1000,
            "deadline_mode": "normal",
            "elapsed_ms": 100,
            "outcome": "completed",
            "visible": "unobserved",
            "reset": "unobserved",
            "token_path": "unobserved",
            "client_usd": 0,
        },
    }
    unavailable = {
        **value,
        "runs": {"feasibility": cheap},
        "reason": "native_observer_unavailable",
        "next_condition": collector.MISSING["native_observer_unavailable"],
    }
    path.unlink()
    receipts.publish(path, unavailable)
    assert (
        receipts.read_client_original(tmp_path, manifest)["reason"] == "native_observer_unavailable"
    )
    path.unlink()
    receipts.publish(
        path,
        {
            **unavailable,
            "evidence_kind": "named_client_instrumented_backend",
            "runs": {
                "feasibility": cheap,
                "baseline": {
                    **cheap,
                    "arm_id": "b" * 64,
                    "native": {**cheap["native"], "arm_id": "b" * 64},
                },
            },
        },
    )
    with pytest.raises(receipts.ReceiptError, match="measure_native_feasibility"):
        receipts.read_client_original(tmp_path, manifest)

    cheap["native"]["visible"] = "none"
    baseline = {
        **cheap,
        "arm_id": "b" * 64,
        "native": {**cheap["native"], "arm_id": "b" * 64, "call_sha256": "c" * 64},
        "work": {
            "ordinal": 1,
            "call_sha256": "c" * 64,
            "token_type": None,
            "token_zero": False,
            "synthetic_updates": 0,
            "writer_success": True,
            "cancelled": False,
            "writer_started_ns": 1,
            "writer_settled_ns": 100_000_001,
            "stage_sha256": "d" * 64,
            "stage_published": True,
            "published_generation_sha256": "d" * 64,
            "fresh_generation_sha256": "d" * 64,
            "staged_files": 3,
            "fresh_rows": 3,
            "fresh_attributed_rows": 3,
        },
    }
    completed = {
        **value,
        "evidence_kind": "named_client_instrumented_backend",
        "runs": {"feasibility": cheap, "baseline": baseline},
        "disposition": "decline",
        "reason": "short_tokenless_completion",
        "next_condition": None,
    }
    path.unlink()
    receipts.publish(path, completed)
    assert receipts.read_client_original(tmp_path, manifest)["disposition"] == "decline"
    for field, changes, error in (
        ("work", {"stage_sha256": None}, "backend_publication"),
        ("work", {"fresh_rows": 1, "fresh_attributed_rows": 1}, "backend_publication"),
        ("work", {"fresh_generation_sha256": "f" * 64}, "backend_publication"),
        ("work", {"writer_settled_ns": 101_000_002}, "measure_native_completion"),
        ("work", {"cancelled": True}, "measure_native_completion"),
        ("native", {"arm_id": cheap["arm_id"]}, "native_run_binding"),
        ("native", {"call_sha256": "f" * 64}, "native_run_binding"),
    ):
        invalid = copy.deepcopy(completed)
        invalid["runs"]["baseline"][field].update(changes)
        path.unlink()
        receipts.publish(path, invalid)
        with pytest.raises(receipts.ReceiptError, match=error):
            receipts.read_client_original(tmp_path, manifest)

    # An integer-millisecond observer can round down by one tick.
    baseline["work"]["writer_settled_ns"] = 101_000_001
    path.unlink()
    receipts.publish(path, completed)
    assert receipts.read_client_original(tmp_path, manifest)["disposition"] == "decline"

    matched = copy.deepcopy(completed)
    base = matched["runs"]["baseline"]
    base["work"]["token_type"] = "int"
    probe = matched["runs"]["probe"] = copy.deepcopy(base)
    probe.update(arm="emitting", arm_id="e" * 64)
    probe["native"].update(arm_id=probe["arm_id"], call_sha256="f" * 64, visible="advance")
    probe["work"].update(call_sha256="f" * 64, synthetic_updates=1)
    matched.update(disposition="adopt", reason="native_visible_advance")
    for run in (base, probe):
        for field, changes in (
            ("work", {"writer_settled_ns": 900_000_001}),
            ("work", {"cancelled": True}),
        ):
            saved = run[field].copy()
            run[field].update(changes)
            assert collector.decision(base, probe) == ("open", "comparison_inconclusive")
            path.unlink()
            receipts.publish(path, matched)
            with pytest.raises(receipts.ReceiptError, match="measure_native_completion"):
                receipts.read_client_original(tmp_path, manifest)
            run[field] = saved
    base["native"].update(outcome="timeout", elapsed_ms=1000)
    base["work"].update(writer_settled_ns=1_200_000_001, cancelled=True)
    path.unlink()
    receipts.publish(path, matched)
    assert receipts.read_client_original(tmp_path, manifest)["disposition"] == "adopt"

    for nonce, disposition, observation in (("1", "adopt", matched), ("2", "decline", completed)):
        scope_root = tmp_path / f"claims-{disposition}"
        scope_root.mkdir(mode=0o700)
        scope_manifest = {**manifest, "nonce": nonce * 32}
        scope_binding = receipts.binding(scope_manifest)
        receipts.publish(scope_root / "july-storage.json", storage)
        scope_auth = scope_root / "native-authorization.json"
        receipts.publish(scope_auth, {**auth, "binding": scope_binding})
        auth_digest = receipts.digest(scope_auth)
        receipts.publish(
            scope_root / "native-started.json",
            {
                **receipts.load(tmp_path / "native-started.json"),
                "binding": scope_binding,
                "authorization_sha256": auth_digest,
            },
        )
        receipts.publish(
            scope_root / "client-progress.json",
            {
                **observation,
                "binding": scope_binding,
                "authorization_sha256": auth_digest,
                "collected_ns": time.time_ns(),
            },
        )
        admitted = receipts.read_client_original(scope_root, scope_manifest)
        scope = receipts.claims_measured_scope(admitted, scope_manifest)
        assert scope["disposition"] == disposition and scope["fixture_sha256"] == fixture
        assert scope["reason"] == admitted["reason"]
        with pytest.raises(receipts.ReceiptError, match="claims_native_disposition_scope"):
            receipts.claims_measured_scope(
                {**admitted, "operation": "different_scope"}, scope_manifest
            )
        with pytest.raises(receipts.ReceiptError, match="claims_native_disposition_kind"):
            receipts.claims_measured_scope(
                {**admitted, "evidence_kind": "offline_no_version_probe"}, scope_manifest
            )

    path.unlink()
    legacy = {
        key: value[key]
        for key in (
            "binding",
            "storage_sha256",
            "collected_ns",
            "client",
            "reference",
            "operation",
            "owner",
        )
    }
    receipts.publish(
        path,
        {
            **legacy,
            "schema": "mcp_protocol_client_progress.v1",
            "version": None,
            "evidence_kind": "local_version_probe",
            "authority": manifest["measure"]["authority"],
            "disposition": "open",
            "reason": "client_version_unavailable",
            "observed_spend_usd": {"client": 0, "indexer": 0},
            "next_condition": "authorized_fixture_july_call_with_native_observers",
        },
    )
    with pytest.raises(receipts.ReceiptError, match="measure_client_mode"):
        receipts.read_client_original(tmp_path, manifest)
    (tmp_path / "native-started.json").unlink()
    assert receipts.read_client_original(tmp_path, manifest)["disposition"] == "open"


def _check_checkout_boundary(root, monkeypatch):
    source, verifier, external = (root / name for name in ("source", "verifier", "external"))
    for path in (source, verifier, external):
        path.mkdir(mode=0o700)
    receipts.verify_external_root(external, source, verifier)
    for path in (source, verifier):
        with pytest.raises(receipts.ReceiptError, match="^checkout_evidence_root$"):
            receipts.verify_external_root(path / "evidence", source, verifier)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    subprocess.run(["git", "init", "-q"], cwd=verifier, check=True)
    script = verifier / "scripts" / "protocol_receipts.py"
    for filename in receipts.VERIFIER_FILES:
        file = verifier / filename
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text("# fixture verifier\n")
    subprocess.run(["git", "add", "."], cwd=verifier, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=verifier,
        check=True,
    )
    revision = receipts.git_revision(verifier)
    receipts.verify_checkout(verifier, revision)
    config = verifier / "pytest.ini"
    config.write_text("[pytest]\ntimeout = 301\n")
    with pytest.raises(receipts.ReceiptError, match="^verifier_checkout$"):
        receipts.verify_checkout(verifier, revision)
    config.write_text("# fixture verifier\n")
    for relative in ("conftest.py", "tests/docs/conftest.py", "tests/smoke/conftest.py"):
        extra = verifier / relative
        extra.write_text("# Unexpected pytest input\n")
        with pytest.raises(receipts.ReceiptError, match="^verifier_conftest$"):
            receipts.verify_checkout(verifier, revision)
        extra.unlink()
    receipts.verify_checkout(verifier, revision)
    receipts.verify_pytest_plugins(verifier)
    extra = verifier / "pytest_timeout.py"
    extra.write_text("# Unexpected plugin origin\n")
    with pytest.raises(receipts.ReceiptError, match="^pytest_module_origin$"):
        receipts.verify_pytest_plugins(verifier)
    extra.unlink()
    shadow = verifier / "pytest.py"
    shadow.touch()
    with pytest.raises(receipts.ReceiptError, match="^verifier_import_shadow$"):
        receipts.verify_checkout(verifier, revision)
    shadow.unlink()
    script.write_text("# changed fixture verifier\n")
    with pytest.raises(receipts.ReceiptError, match="^verifier_checkout$"):
        receipts.verify_checkout(verifier, revision)
    subprocess.run(
        ["git", "update-index", "--assume-unchanged", str(script.relative_to(verifier))],
        cwd=verifier,
        check=True,
    )
    with pytest.raises(receipts.ReceiptError, match="^verifier_bytes$"):
        receipts.verify_checkout(verifier, revision)


def _check_process_tree(root, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(receipts.__file__).resolve().parent))
    from release_smoke import ProtocolTreeCancelled, run_protocol_tree

    marker = root / "worker.pid"
    parent = (
        "import os,pathlib,subprocess,sys,time; "
        "p=subprocess.Popen([sys.executable,'-c','import signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)'], "
        "start_new_session=True); "
        "pathlib.Path(sys.argv[1]).write_text(f'{os.getpid()} {p.pid}'); "
        "time.sleep(30)"
    )
    for timeout, expected in ((2, subprocess.TimeoutExpired), (10, ProtocolTreeCancelled)):
        timer = None
        if expected is ProtocolTreeCancelled:
            timer = threading.Timer(2, lambda: os.kill(os.getpid(), signal.SIGTERM))
            timer.start()
        try:
            with pytest.raises(expected):
                run_protocol_tree(
                    [sys.executable, "-c", parent, str(marker)], root, dict(os.environ), timeout
                )
        finally:
            if timer is not None:
                timer.cancel()
                timer.join()
        for pid in map(int, marker.read_text().split()):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        marker.unlink()

    import release_smoke

    events = []
    clock = iter((0, 0, 11, 12))
    waits = iter((0, 0))

    def wait_for_exit(*args):
        try:
            return next(waits), 0
        except StopIteration:
            events.append("reaped")
            raise ChildProcessError from None

    with monkeypatch.context() as patch:
        patch.setattr(
            release_smoke,
            "time",
            SimpleNamespace(
                monotonic=lambda: next(clock), sleep=lambda _: events.append("waiting")
            ),
        )
        patch.setattr(release_smoke.os, "waitpid", wait_for_exit)
        child = SimpleNamespace(returncode=0, poll=lambda: 0)
        supervisor = SimpleNamespace(children=lambda **_: [])
        assert release_smoke._drain_protocol_tree(child, supervisor) is True
    assert events == ["waiting", "waiting", "reaped"]


def _check_applicability():
    context = receipts.OutcomeContext(
        "task-run", "reindex-case", 3, "3", "after-tasks", "2025-11-25", "scoped"
    )
    outcome = ("TASKS", "reindex", "task_result", "success")
    packaged = receipts.OutcomeWitness("packaged_stdio", context, *outcome)
    storage = replace(packaged, kind="independent_storage")
    changed = replace(storage, context=replace(context, case="summary-case"))
    sync = replace(
        packaged,
        context=replace(
            context, run="tools-run", case="reindex-sync-case", checkpoint="after-tools"
        ),
        phase="TOOLS",
        mode="sync",
    )
    sync_id = receipts.outcome_id("TOOLS", "reindex", "sync", "success")
    ledger = {"wire/1": packaged, "storage/1": storage, "storage/2": changed, sync_id: sync}
    ids = {"packaged_stdio": "wire/1", "independent_storage": "storage/1"}
    receipts.verify_outcome_links(
        *outcome,
        "EC-TASKS-3",
        "tool_result",
        ids,
        ledger,
        context,
        sync_id,
        tools_sync_context=sync.context,
    )
    other_task = replace(context, fixture_variant="whole-directory")
    other_sync = replace(sync, context=replace(sync.context, fixture_variant="whole-directory"))
    for task_context, sync_witness, matches in (
        (other_task, sync, False),
        (context, other_sync, False),
        (other_task, other_sync, True),
    ):
        paired_ledger = {
            **ledger,
            "wire/1": replace(packaged, context=task_context),
            "storage/1": replace(storage, context=task_context),
            sync_id: sync_witness,
        }
        args = (*outcome, "EC-TASKS-3", "tool_result", ids, paired_ledger, task_context, sync_id)
        if matches:
            receipts.verify_outcome_links(*args, tools_sync_context=sync_witness.context)
        else:
            with pytest.raises(receipts.ReceiptError, match="^outcome_tools_sync$"):
                receipts.verify_outcome_links(*args, tools_sync_context=sync_witness.context)
    for missing in (
        {"fixture_variant": ""},
        {"fixture_variant": " \t"},
        {"protocol": ""},
        {"protocol": " \t"},
    ):
        task_context = replace(context, **missing)
        sync_context = replace(sync.context, **missing)
        paired_ledger = {
            **ledger,
            "wire/1": replace(packaged, context=task_context),
            "storage/1": replace(storage, context=task_context),
            sync_id: replace(sync, context=sync_context),
        }
        with pytest.raises(receipts.ReceiptError, match="^outcome_frame$"):
            receipts.verify_outcome_links(
                *outcome,
                "EC-TASKS-3",
                "tool_result",
                ids,
                paired_ledger,
                task_context,
                sync_id,
                tools_sync_context=sync_context,
            )
    ledger["injected/1"] = replace(
        packaged, kind="injected_handler", injected_components=("dispatcher.index",)
    )
    injected_ids = {"injected_handler": "injected/1", "independent_storage": "storage/1"}
    with pytest.raises(receipts.ReceiptError, match="^outcome_evidence_kinds$"):
        receipts.verify_outcome_links(
            *outcome,
            "EC-TASKS-3",
            "tool_result",
            injected_ids,
            ledger,
            context,
            sync_id,
            injected_components=("dispatcher.index",),
        )
    receipts.verify_outcome_links(
        *outcome,
        "EC-TASKS-3",
        "tool_result",
        {**ids, **injected_ids},
        ledger,
        context,
        sync_id,
        tools_sync_context=sync.context,
        injected_components=("dispatcher.index",),
    )
    with pytest.raises(receipts.ReceiptError, match="^outcome_tools_sync$"):
        receipts.verify_outcome_links(
            *outcome, "EC-TASKS-3", "tool_result", ids, ledger, context, "wire/1"
        )
    for mutation in (
        {"run": "unadmitted-run"},
        {"case": "unrelated-case"},
        {"protocol": "2026-07-28"},
        {"fixture_variant": "other-scope"},
        {"frame": 3.0},
    ):
        altered = replace(sync, context=replace(sync.context, **mutation))
        with pytest.raises(receipts.ReceiptError, match="^outcome_tools_sync$"):
            receipts.verify_outcome_links(
                *outcome,
                "EC-TASKS-3",
                "tool_result",
                ids,
                {**ledger, sync_id: altered},
                context,
                sync_id,
                tools_sync_context=sync.context,
            )
    pmcp = replace(context, case="list-case", pmcp_disposition="forwarded")
    listing = ("TASKS", "tasks/list", "task", "invalid_cursor")
    ledger["wire/2"] = receipts.OutcomeWitness(
        "packaged_stdio", replace(pmcp, pmcp_disposition=None), *listing
    )
    ledger["pmcp/2"] = receipts.OutcomeWitness("pmcp_consumer", pmcp, *listing)
    listing_ids = {"packaged_stdio": "wire/2", "pmcp_consumer": "pmcp/2"}
    receipts.verify_outcome_links(*listing, "EC-TASKS-4", "rpc_error", listing_ids, ledger, pmcp)
    with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
        receipts.verify_outcome_links(
            *listing,
            "EC-TASKS-4",
            "rpc_error",
            listing_ids,
            ledger,
            replace(pmcp, pmcp_disposition="local"),
        )
    for operation in ("reindex", "write_summaries"):
        creation = ("TASKS", operation, "task", "success")
        ledger["wire/create"] = receipts.OutcomeWitness("packaged_stdio", context, *creation)
        for envelope in ("rpc_result", "tool_result"):
            if envelope == "rpc_result":
                receipts.verify_outcome_links(
                    *creation,
                    "EC-TASKS-2",
                    envelope,
                    {"packaged_stdio": "wire/create"},
                    ledger,
                    context,
                )
            else:
                with pytest.raises(receipts.ReceiptError, match="^outcome_envelope$"):
                    receipts.verify_outcome_links(
                        *creation,
                        "EC-TASKS-2",
                        envelope,
                        {"packaged_stdio": "wire/create"},
                        ledger,
                        context,
                    )
    for operation, mode, inapplicable in (
        ("tasks/get", "task", "invalid_cursor"),
        ("search_code", "task_result", "hit"),
        ("write_summaries", "task", "checkpoint_owner"),
        ("search_code", "sync", "capacity"),
        ("handshake", "sync", "initialization_error"),
    ):
        phase = "TOOLS" if mode == "sync" else "TASKS"
        assert receipts.outcome_contract(phase, operation, mode, inapplicable)["unreachable_reason"]
        with pytest.raises(receipts.ReceiptError, match="^outcome_inapplicable$"):
            receipts.verify_outcome_links(
                phase, operation, mode, inapplicable, "", "", {}, {}, context
            )
    with pytest.raises(receipts.ReceiptError, match="^outcome_evidence_kinds$"):
        receipts.verify_outcome_links(
            "TASKS",
            "reindex",
            "task_result",
            "success",
            "EC-TASKS-3",
            "tool_result",
            {"packaged_stdio": "wire/1"},
            ledger,
            context,
        )
    for wrong_id in ("storage/missing", "storage/2"):
        with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
            receipts.verify_outcome_links(
                *outcome,
                "EC-TASKS-3",
                "tool_result",
                {**ids, "independent_storage": wrong_id},
                ledger,
                context,
                sync_id,
                tools_sync_context=sync.context,
            )


def _check_tools_checkpoints():
    candidate = receipts.OutcomeContext(
        "candidate",
        "consumer-case",
        1,
        "call",
        "after-tools",
        "2025-11-25",
        "authenticated",
        "forwarded",
    )
    baseline = replace(candidate, run="baseline", checkpoint="before", pmcp_disposition="local")
    for operation, mode, outcome, envelope in (
        ("tools/call", "sync", "unknown_name", "rpc_error"),
        ("unknown_rpc_method", "sync", "unknown_method", "rpc_error"),
        ("reindex", "task", "capacity", "tool_result"),
        ("write_summaries", "task", "capacity", "tool_result"),
    ):
        branch = ("TOOLS", operation, mode, outcome)
        packaged = receipts.OutcomeWitness(
            "packaged_stdio", replace(candidate, pmcp_disposition=None), *branch
        )
        consumer = receipts.OutcomeWitness("pmcp_consumer", candidate, *branch)
        before = replace(consumer, context=baseline)
        ledger = {"wire/call": packaged, "pmcp/after": consumer, "pmcp/before": before}
        installed = {"packaged_stdio": "wire/call"}
        after = {**installed, "pmcp_consumer": "pmcp/after"}
        paired = {**after, "pmcp_baseline": "pmcp/before"}
        receipts.verify_outcome_links(
            *branch,
            "EC-TOOLS-3",
            envelope,
            paired,
            ledger,
            candidate,
            tools_baseline_context=baseline,
        )
        for blank_run in ("", " \t"):
            missing_run = replace(baseline, run=blank_run)
            with pytest.raises(receipts.ReceiptError, match="^outcome_pmcp_context$"):
                receipts.verify_outcome_links(
                    *branch,
                    "EC-TOOLS-3",
                    envelope,
                    paired,
                    {**ledger, "pmcp/before": replace(before, context=missing_run)},
                    candidate,
                    tools_baseline_context=missing_run,
                )
        for incomplete in (installed, after, {**installed, "pmcp_consumer": "pmcp/before"}):
            with pytest.raises(receipts.ReceiptError, match="^outcome_evidence_kinds$"):
                receipts.verify_outcome_links(
                    *branch,
                    "EC-TOOLS-3",
                    envelope,
                    incomplete,
                    ledger,
                    candidate,
                    tools_baseline_context=baseline,
                )
        with pytest.raises(receipts.ReceiptError, match="^outcome_pmcp_context$"):
            receipts.verify_outcome_links(
                *branch,
                "EC-TOOLS-3",
                envelope,
                paired,
                ledger,
                baseline,
                tools_baseline_context=baseline,
            )
        for wrong_context in (
            replace(candidate, checkpoint="after-tasks"),
            replace(candidate, fixture_variant="different"),
            replace(candidate, pmcp_disposition="local"),
            replace(candidate, frame=True),
        ):
            with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
                receipts.verify_outcome_links(
                    *branch,
                    "EC-TOOLS-3",
                    envelope,
                    paired,
                    {**ledger, "pmcp/after": replace(consumer, context=wrong_context)},
                    candidate,
                    tools_baseline_context=baseline,
                )


def _check_tasks_capacity() -> None:
    candidate = receipts.OutcomeContext(
        "tasks-run",
        "tasks-capacity",
        1,
        "call",
        "after-tasks",
        "2025-11-25",
        "authenticated",
        "forwarded",
    )
    previous = replace(candidate, run="tools-run", case="tools-capacity", checkpoint="after-tools")
    baseline = replace(
        previous,
        run="before-run",
        case="before-capacity",
        checkpoint="before",
        pmcp_disposition="local",
    )
    for operation in ("reindex", "write_summaries"):
        branch = ("TASKS", operation, "task", "capacity")
        prior_branch = ("TOOLS", operation, "task", "capacity")
        ids = {
            "packaged_stdio": "wire/tasks",
            "pmcp_consumer": "pmcp/tasks",
            "pmcp_baseline": "pmcp/before",
            "pmcp_after_tools": "pmcp/tools",
        }
        ledger = {
            "wire/tasks": receipts.OutcomeWitness(
                "packaged_stdio", replace(candidate, pmcp_disposition=None), *branch
            ),
            "pmcp/tasks": receipts.OutcomeWitness("pmcp_consumer", candidate, *branch),
            "pmcp/before": receipts.OutcomeWitness("pmcp_consumer", baseline, *prior_branch),
            "pmcp/tools": receipts.OutcomeWitness("pmcp_consumer", previous, *prior_branch),
        }

        def verify(
            links: dict[str, str] = ids,
            witnesses: dict[str, receipts.OutcomeWitness] = ledger,
            current: receipts.OutcomeContext = candidate,
            before: receipts.OutcomeContext = baseline,
            after_tools: receipts.OutcomeContext = previous,
            criterion: str = "EC-TASKS-4",
        ) -> None:
            receipts.verify_outcome_links(
                *branch,
                criterion,
                "tool_result",
                links,
                witnesses,
                current,
                tools_baseline_context=before,
                tools_checkpoint_context=after_tools,
            )

        assert receipts.outcome_contract(*branch)["pmcp_checkpoints"] == (
            "before",
            "after-tools",
            "after-tasks",
        )
        verify()
        for role in ids:
            with pytest.raises(receipts.ReceiptError, match="^outcome_evidence_kinds$"):
                verify(links={key: value for key, value in ids.items() if key != role})
        with pytest.raises(receipts.ReceiptError, match="^outcome_criterion$"):
            verify(criterion="EC-TOOLS-3")
        for contexts in (
            {"current": previous},
            {"before": previous, "after_tools": baseline},
            {"after_tools": replace(previous, run=baseline.run)},
            {"after_tools": replace(previous, run=candidate.run)},
        ):
            with pytest.raises(receipts.ReceiptError, match="^outcome_pmcp_context$"):
                verify(**contexts)
        swapped = {**ids, "pmcp_consumer": "pmcp/tools", "pmcp_after_tools": "pmcp/tasks"}
        with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
            verify(links=swapped)
        for role, wrong_phase in (
            ("pmcp/tasks", "TOOLS"),
            ("pmcp/tools", "TASKS"),
            ("pmcp/before", "TASKS"),
        ):
            with pytest.raises(receipts.ReceiptError, match="^outcome_witness_link$"):
                verify(witnesses={**ledger, role: replace(ledger[role], phase=wrong_phase)})


def _check_output_audit(root):
    audited = root / "audited"
    audited.mkdir(mode=0o700)
    nested = audited / "nested"
    nested.mkdir(mode=0o700)
    diagnostic = nested / "backend.log"
    diagnostic.touch(mode=0o600)
    diagnostic.write_text("projected evidence\n")
    receipts.audit_outputs(audited)
    diagnostic.write_text("WIRE_PRIVATE_DIAGNOSTIC_SENTINEL\n")
    with pytest.raises(receipts.ReceiptError, match="^diagnostic_output$"):
        receipts.audit_outputs(audited)
    diagnostic.chmod(0o644)
    with pytest.raises(receipts.ReceiptError, match="^unsafe_mode$"):
        receipts.audit_outputs(audited)
    diagnostic.unlink()
    scratch = root / "pytest-scratch.control"
    scratch.mkdir(mode=0o700)
    (scratch / "escaped.log").touch()
    with pytest.raises(receipts.ReceiptError, match="^fixture_diagnostic_sink$"):
        receipts.clean_pytest_scratch(root, scratch)
    assert not scratch.exists()


def test_wire_receipt_controls(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    root.chmod(0o700)
    _check_checkout_boundary(root, monkeypatch)
    if sys.platform == "linux":
        # The WIRE process supervisor must own every child it can reap.
        # TOOLS runs this control after other fixtures that can retain workers.
        subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from pathlib import Path; from pytest import MonkeyPatch; "
                "from tests.test_mcp_protocol_receipts import _check_process_tree; "
                "patch = MonkeyPatch(); _check_process_tree(Path(sys.argv[1]), patch); patch.undo()",
                str(root),
            ],
            cwd=Path(receipts.__file__).resolve().parents[1],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=20,
        )
    _check_applicability()
    _check_tools_checkpoints()
    _check_tasks_capacity()
    _check_output_audit(root)
    install = root / "install"
    install.mkdir(mode=0o700)
    (install / "wheel").mkdir(mode=0o700)
    wheel = install / "wheel" / "fixture.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "index_it_mcp-1.6.0.dist-info/METADATA",
            "Name: index-it-mcp\nVersion: 1.6.0\n",
        )
    wheel.chmod(0o600)
    entrypoint = install / "venv/bin/index-it-mcp"
    entrypoint.parent.mkdir(parents=True)
    entrypoint.touch()
    entrypoint.chmod(0o700)
    constraints = install / "constraints.txt"
    constraints.touch(mode=0o600)

    revision = receipts.git_revision(Path(receipts.__file__).resolve().parents[1])
    manifest = {
        "schema": "mcp_protocol_run.v1",
        "phase": "WIRE",
        "nonce": "a" * 32,
        "owner": os.getuid(),
        "authority": "disposable_local_fixture",
        "verifier_revision": revision,
        "source_revision": "b" * 40,
        "source_checkout": str(root.parent / "source-checkout"),
        "platform": [platform.system(), platform.machine()],
        "lock_sha256": "c" * 64,
        "fixture_sha256": "d" * 64,
        "config_sha256": "e" * 64,
        "wheel": str(wheel),
        "wheel_sha256": receipts.digest(wheel),
        "install_root": str(install),
        "verifier_python": sys.executable,
        "caps": {"workers": 2, "memory_bytes": 536870912},
        "scenarios": {kind: list(ids) for kind, ids in receipts.SCENARIOS.items()},
    }
    path = root / "run.json"
    receipts.publish(path, manifest)
    receipts.publish(
        install / "install.json",
        {
            "wheel": str(wheel),
            "wheel_sha256": manifest["wheel_sha256"],
            "source_revision": manifest["source_revision"],
            "lock_sha256": manifest["lock_sha256"],
            "entrypoint": str(entrypoint),
            "entrypoint_sha256": receipts.digest(entrypoint),
            "constraints_sha256": receipts.digest(constraints),
            "python": str(entrypoint.parent / "python"),
            "dependencies": {},
        },
    )
    # This fixture controls the checker. Physical package validation runs in packaged replay.
    monkeypatch.setattr(receipts, "verify_install_files", lambda *_: {})
    monkeypatch.setattr(receipts, "verify_checkout", lambda *_: None)
    monkeypatch.setattr(receipts, "verify_source", lambda *_: None)
    monkeypatch.setattr(receipts, "verify_environments", lambda *_: None)
    for key, value in {
        "EVIDENCE_ROOT": str(root),
        "RUN_MANIFEST": str(path),
        "WHEEL": str(wheel),
        "WHEEL_SHA256": manifest["wheel_sha256"],
        "INSTALL_ROOT": str(install),
        "VERIFIER_PYTHON": sys.executable,
    }.items():
        monkeypatch.setenv("MCP_PROTOCOL_" + key, value)
    assert receipts.preflight(path, root) == manifest

    wire = {
        "schema": "mcp_protocol_wire.v1",
        "binding": receipts.binding(manifest),
        "started_ns": 1,
        "elapsed_ns": 1,
        "sessions": {},
        "witnesses": {
            "sibling_common_dir": True,
            "default_ready_after_sibling": True,
            "wrong_interpreter": "identity_prefix",
            "missing_cap": "identity_caps",
        },
    }

    def identity(pid):
        return {
            "origin": "retained_venv",
            "python": [3, 14, 0],
            "versions": {"index-it-mcp": "1.6.0", "mcp": "2.3.0", "mcp-types": "2.3.0"},
            "workers": 2,
            "memory_bytes": 536870912,
            "pid": pid,
            "rss_bytes": 1024,
        }

    wire["probe"] = identity(1)
    for pid, (label, methods) in enumerate(receipts.SESSION_METHODS.items(), 2):
        frames = []
        outcomes = iter(receipts.TOOL_OUTCOMES[label])
        operations = iter(receipts.TOOL_OPERATIONS[label])
        for seq, method in enumerate(methods, 1):
            frame = {
                "method": method,
                "operation": next(operations) if method == "tools/call" else method,
                "mode": "sync",
                "variant": "obsolete_task" if (label, seq) == ("mutations", 3) else "ordinary",
                "commit_count": (
                    None
                    if (label, seq) in {("transitions", 10), ("mutations", 1), ("mutations", 3)}
                    else 0
                ),
                "sent": seq,
                "pid": pid,
                "received": seq,
                "elapsed_ns": 1,
            }
            shape = {"identity_matches": True}
            if label != "november":
                shape.update(resultType="complete", ttlMs=0, cacheScope="private")
            envelope, outcome = "rpc_result", "success"
            if label == "retry" and seq == 1:
                envelope, outcome = "rpc_error", "unsupported_version"
                shape = {"code": -32022, "request_matches": True, "supports_july": True}
            elif method == "notifications/initialized":
                envelope, outcome, shape = "notification", "sent", {}
                frame["received"] = None
            elif method == "initialize":
                shape["negotiated"] = "2025-11-25"
            elif method == "tools/list":
                shape["tools"] = list(receipts.CATALOG)
            elif method == "server/discover":
                shape.update(
                    versions=["2026-07-28"], capabilities={"tools": {"listChanged": False}}
                )
            else:
                envelope, outcome = "tool_result", next(outcomes)
                shape = {
                    "isError": outcome in {"handshake_required", "index_unavailable"},
                    "text": "json",
                    "structured": True,
                }
                if outcome == "ready_miss":
                    shape.update({"readiness": "ready", "results_count": 0})
            frames.append(
                {
                    **frame,
                    "envelope": envelope,
                    "outcome": outcome,
                    "outcome_id": receipts.outcome_id("WIRE", frame["operation"], "sync", outcome),
                    "shape": shape,
                    "sha256": receipts.projection_digest(shape),
                }
            )
        wire["sessions"][label] = {
            "identity": identity(pid),
            "frames": frames,
            "exit_code": 0,
            "stderr_lines": 1,
            "reported_evictions": 0,
            "stderr_control_seen": label == "first_call",
            "backend_peak_rss": 1024,
            "worker_tree_peak_rss": 0,
        }
    wire["storage"] = [
        {
            "kind": "independent_storage",
            "session": session,
            "frames": frames,
            "timing": timing,
            "scope": scope,
            "state": state,
            "generation": generation,
            "symbols": receipts.STORAGE_SYMBOLS.copy() if generation else {},
            "pid": wire["sessions"][session]["identity"]["pid"],
            "witness_id": receipts.storage_id(session, frames[0], timing),
            "read_after": read_after,
        }
        for (session, frames, timing, scope, state, generation), read_after in zip(
            receipts.STORAGE_LINKS, receipts.STORAGE_READ_POSITIONS, strict=True
        )
    ]
    wire["cases"] = [receipts.wire_case(name, wire["storage"]) for name in receipts.PACKAGED]
    wire_path = root / "wire.json"
    receipts.publish(wire_path, wire)
    receipts.verify_wire(root, manifest)
    altered = copy.deepcopy(wire)
    ready_miss = altered["sessions"]["queries"]["frames"][2]
    ready_miss["shape"]["results_count"] = False
    ready_miss["sha256"] = receipts.projection_digest(ready_miss["shape"])
    wire_path.unlink()
    receipts.publish(wire_path, altered)
    with pytest.raises(receipts.ReceiptError, match="^tool_shape$"):
        receipts.verify_wire(root, manifest)
    wire_path.unlink()
    receipts.publish(wire_path, wire)
    for altered, reason in [
        (wire["storage"][:-1], "storage_witness_count"),
        ([wire["storage"][1], wire["storage"][0], *wire["storage"][2:]], "storage_link"),
        (
            [
                *wire["storage"][:-1],
                {
                    **wire["storage"][-1],
                    "symbols": {
                        **receipts.STORAGE_SYMBOLS,
                        "comparator": "f" * 64,
                    },
                },
            ],
            "storage_symbols",
        ),
    ]:
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_storage(altered, wire["sessions"])

    for target, key, value, reason in [
        (("probe",), "python", [3, 13, 5], "identity_python"),
        (("probe", "versions"), "mcp", "1.27.0", "identity_sdk"),
        (("probe",), "origin", "checkout", "identity_origin"),
        (("sessions", "first_call", "identity"), "workers", None, "identity_caps"),
        (("sessions", "first_call", "identity"), "workers", 3, "identity_caps"),
        (
            ("sessions", "retry", "identity", "versions"),
            "index-it-mcp",
            "0.0.0",
            "identity_package",
        ),
        (("binding",), "nonce", "f" * 32, "wire_binding"),
        (("binding",), "wheel_sha256", "f" * 64, "wire_binding"),
        (("cases", 5), "evidence_kind", "synthetic_peer", "wire_case_binding"),
        (("cases", 1), "frames", [True], "wire_case_binding"),
        (("storage", 0), "frames", [True, 2, 3], "storage_link"),
        (("storage", 0), "frames", [1.0, 2, 3], "storage_link"),
        (("witnesses",), "sibling_common_dir", 1, "wire_witnesses"),
        (("witnesses",), "default_ready_after_sibling", 1, "wire_witnesses"),
        (("sessions", "retry", "frames", 1), "received", 1, "frame_correlation"),
        (("sessions", "retry", "frames", 1), "pid", 9999, "frame_boot_identity"),
        (("sessions", "first_call", "frames", 0), "method", "server/discover", "frame_sequence"),
        (("sessions", "fresh_auth", "frames", 0), "outcome", "success", "tool_shape"),
        (
            ("sessions", "retry", "frames", 1, "shape"),
            "cacheScope",
            "WIRE_VALUE_SENTINEL",
            "catalog_shape",
        ),
        (("sessions", "retry", "frames", 1), "WIRE_KEY_SENTINEL", True, "unexpected_keys"),
        (
            ("sessions", "transitions"),
            "frames",
            wire["sessions"]["transitions"]["frames"][:7]
            + wire["sessions"]["transitions"]["frames"][9:],
            "transitions_frame_count",
        ),
    ]:
        altered = copy.deepcopy(wire)
        parent = altered
        for component in target:
            parent = parent[component]
        if value is None:
            del parent[key]
            reason = "unexpected_keys"
        else:
            parent[key] = value
        wire_path.unlink()
        receipts.publish(wire_path, altered)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_wire(root, manifest)

    wire_path.unlink()
    with pytest.raises(receipts.ReceiptError, match="^missing_wire$"):
        receipts.verify_wire(root, manifest)
    wire_path.symlink_to(path)
    with pytest.raises(receipts.ReceiptError, match="^unsafe_path$"):
        receipts.verify_wire(root, manifest)
    with pytest.raises(receipts.ReceiptError, match="^stale_destination$"):
        receipts.publish(wire_path, wire)
    wire_path.unlink()
    os.link(path, wire_path)
    with pytest.raises(receipts.ReceiptError, match="^unsafe_owner_or_link$"):
        receipts.verify_wire(root, manifest)
    wire_path.unlink()
    wheel.write_bytes(b"stale")
    with pytest.raises(receipts.ReceiptError, match="^wheel_digest$"):
        receipts.preflight(path, root)
    wheel.unlink()
    with pytest.raises(receipts.ReceiptError, match="^missing_wheel$"):
        receipts.preflight(path, root)

    def observation_for(case):
        if case == "development_child_identity":
            return {
                "origin": "development_checkout",
                "python": [3, 14, 0],
                "versions": {"index-it-mcp": "1.6.0", "mcp": "2.3.0", "mcp-types": "2.3.0"},
                "workers": 2,
                "memory_bytes": 536870912,
                "diagnostic_observed": True,
            }
        if case == "retry_version_error":
            return {
                "methods": ["server/discover", "server/discover"],
                "offers": ["2099-01-01", "2026-07-28"],
            }
        if case in {"fallback_legacy_reply", "fallback_timeout"}:
            return {
                "methods": ["server/discover", "initialize", "notifications/initialized"],
                "offers": ["2026-07-28"],
            }
        era = case.removeprefix("legacy_")
        if era not in receipts.LEGACY:
            return None
        return {
            "offered": era,
            "negotiated": era,
            "transport": "locked_sdk_stdio",
            "handler": "injected_call_tool",
            "frames": [
                {
                    "method": method,
                    "sent": index,
                    "received": index,
                    "objects": {
                        path: {
                            "keys": sorted(keys),
                            "null": ["value"] if path == "result.structuredContent" else [],
                        }
                        for path, keys in receipts.legacy_frame_schema(index).items()
                    },
                    "envelope": "tool_result" if index in {3, 8} else "rpc_result",
                    "text_sha256": (
                        receipts.projection_digest({"value": None}) if index in {3, 8} else None
                    ),
                }
                for index, method in enumerate(receipts.LEGACY_METHODS, 1)
            ],
        }

    reports = [
        {
            "case_id": case,
            "evidence_kind": kind,
            "nodeid": node,
            "selected": True,
            "outcome": "passed",
            "polarity": "negative_control" if kind == "checker_control" else "positive",
            "observation": observation_for(case),
        }
        for kind, cases in receipts.TESTS.items()
        for case, node in cases.items()
    ]
    reports_by_path = {}
    for name, kinds in receipts.PYTEST_INVOCATIONS.items():
        report_path = root / f"pytest-{name}.json"
        report = {
            "schema": "mcp_protocol_pytest.v1",
            "binding": receipts.binding(manifest),
            "invocation": name,
            "selectors": list(receipts.invocation_selectors(name)),
            "exit_status": 0,
            "cases": [case for case in reports if case["evidence_kind"] in kinds],
        }
        reports_by_path[report_path] = report
        receipts.publish(report_path, report)
    receipts.verify_pytest(root, manifest)
    report_path = root / "pytest-development.json"
    report = reports_by_path[report_path]
    for mutation, reason in [
        (
            lambda cases: next(
                case for case in cases if case["case_id"] == "development_child_identity"
            )["observation"]["versions"].update({"index-it-mcp": "0.0.0"}),
            "development_version",
        ),
        (lambda cases: cases.pop(), "pytest_missing_cases"),
        (lambda cases: cases[0].update(selected=False), "pytest_outcome"),
        (lambda cases: cases[0].update(outcome="skipped"), "pytest_outcome"),
        (
            lambda cases: cases[0].update(evidence_kind="documentation", nodeid=None),
            "pytest_nodeid",
        ),
    ]:
        changed = copy.deepcopy(report)
        mutation(changed["cases"])
        report_path.unlink()
        receipts.publish(report_path, changed)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_pytest(root, manifest)
    for report_path in reports_by_path:
        report_path.unlink()
    report_path = root / "pytest-development.json"
    receipts.publish(report_path, {**report, "cases": reports})
    with pytest.raises(receipts.ReceiptError, match="^pytest_invocations$"):
        receipts.verify_pytest(root, manifest)
    report_path.unlink()

    for mutate, reason in [
        (lambda record: record.update(negotiated="2025-11-25"), "legacy_revision"),
        (lambda record: record["frames"][0].update(received=2), "legacy_correlation"),
        (
            lambda record: record["frames"][2]["objects"]["result.structuredContent"].update(
                null=[]
            ),
            "legacy_inventory",
        ),
        (
            lambda record: record["frames"][2].update(text_sha256=receipts.projection_digest({})),
            "legacy_text",
        ),
        (lambda record: record["frames"][5].update(envelope="tool_result"), "legacy_envelope"),
    ]:
        era = "2024-11-05"
        observation = observation_for(f"legacy_{era}")
        mutate(observation)
        with pytest.raises(receipts.ReceiptError, match=f"^{reason}$"):
            receipts.verify_legacy_inventory(observation, era)

    # Exercise both outcomes in a child pytest invocation. Only the fixture
    # marker and projected metadata may survive its assertion and log output.
    test_dir = root / "tests"
    test_dir.mkdir(mode=0o700)
    test_file = test_dir / "test_mcp2_stdio_wire.py"
    test_file.write_text(
        "import logging, os\n"
        "from pathlib import Path\n"
        "def test_legacy_unknown_offer():\n"
        "    Path('injection-reached').touch()\n"
        "    logging.getLogger().addHandler(logging.FileHandler('diagnostic.log'))\n"
        "    logging.error('WIRE_PYTEST_LOG_SENTINEL')\n"
        "    assert os.environ['WIRE_TEST_POLARITY'] == 'pass', 'WIRE_PYTEST_ASSERT_SENTINEL'\n"
    )
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("MCP_CLAIMS_")},
        "MCP_PROTOCOL_PHASE": "WIRE",
        "PYTHONPATH": str(Path(receipts.__file__).resolve().parents[1]),
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    for polarity, outcome, status in (("pass", "passed", 0), ("fail", "failed", 1)):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-o",
                "log_cli=false",
                "--tb=no",
                "--show-capture=no",
                "-p",
                "tests.mcp_protocol_case_report",
                "-q",
                "tests/test_mcp2_stdio_wire.py",
            ],
            cwd=root,
            env={**env, "WIRE_TEST_POLARITY": polarity},
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == status
        marker = root / "injection-reached"
        assert marker.exists()
        assert not (root / "diagnostic.log").exists()
        marker.unlink()
        (invocation,) = root.glob("pytest-*.json")
        receipt = receipts.load(invocation)
        assert receipt["cases"][0]["outcome"] == outcome
        for output in (result.stdout, result.stderr, invocation.read_bytes()):
            assert b"WIRE_PYTEST_" not in output
        invocation.unlink()
    test_file.unlink()

    monkeypatch.syspath_prepend(str(Path(receipts.__file__).resolve().parent))
    asyncio.run(_reject_contaminated_raw_catalog())


async def _reject_contaminated_raw_catalog():
    from importlib.metadata import version

    from installed_runtime_smoke import _ProtocolConnection

    class Writer:
        def __init__(self):
            self.messages = []

        def write(self, data):
            self.messages.append(json.loads(data))

        async def drain(self):
            pass

    good = {
        "supportedVersions": ["2026-07-28"],
        "capabilities": {"tools": {"listChanged": False}},
        "resultType": "complete",
        "ttlMs": 0,
        "cacheScope": "private",
        "instructions": "fixture catalog",
        "_meta": {
            "io.modelcontextprotocol/serverInfo": {
                "name": "code-index-mcp-fast-search",
                "version": version("index-it-mcp"),
            }
        },
    }
    for value, accepted in (
        (good, True),
        ({**good, "WIRE_RAW_KEY_SENTINEL": True}, False),
        ({**good, "cacheScope": "WIRE_RAW_VALUE_SENTINEL"}, False),
    ):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps({"jsonrpc": "2.0", "id": 1, "result": value}).encode() + b"\n")
        writer = Writer()
        wire = _ProtocolConnection(SimpleNamespace(stdin=writer, stdout=reader, pid=1), modern=True)
        if accepted:
            assert await wire.catalog("server/discover") == good
        else:
            with pytest.raises(AssertionError):
                await wire.catalog("server/discover")
            assert "shape" not in wire.frames[0]
        assert [request["method"] for request in writer.messages] == ["server/discover"]
        assert wire.frames[0]["received"] == 1


def test_claims_reconcile_controls(tmp_path, monkeypatch):
    checkout = Path(receipts.__file__).resolve().parents[1]
    tmp_path.chmod(0o700)
    manifests, interim, final = (tmp_path / name for name in ("manifests", "interim", "final"))
    for root in (manifests, interim, final):
        root.mkdir(mode=0o700)
    manifest = {
        "schema": "mcp_claims_run.v1",
        "phase": "CLAIMS",
        "mode": "interim",
        "nonce": "3" * 32,
        "owner": os.getuid(),
        "verifier_revision": receipts.git_revision(checkout),
        "verifier_python": sys.executable,
        "lock_sha256": receipts.digest(checkout / "uv.lock"),
        "platform": [platform.system(), platform.machine()],
        "originals": dict.fromkeys(
            set(receipts.CLAIMS_ORIGINALS) | {"tools_before", "measure_note"}
        ),
        "nodes": {
            "claims-docs": sorted(receipts.CLAIMS_REQUIRED_DOC_NODES),
            "claims-docs-measure-original": list(
                receipts.CLAIMS_SELECTORS["claims-docs-measure-original"]
            ),
        },
    }
    path = manifests / "interim.json"
    receipts.publish(path, manifest)
    # Synthetic reports only test the consumer, in roots distinct from any
    # driver run. The driver requires its full predeclared collection.
    monkeypatch.setattr(receipts, "verify_pytest_plugins", lambda _: None)
    monkeypatch.setattr(receipts, "verify_checkout", lambda *_: None)
    real_git = receipts.claims_git
    monkeypatch.setattr(
        receipts, "claims_git", lambda *args: b"" if args[0] == "diff" else real_git(*args)
    )
    report = {
        "schema": "mcp_claims_pytest.v1",
        "binding": receipts.claims_report_binding(path, manifest, "claims-docs"),
        "cases": dict.fromkeys(manifest["nodes"]["claims-docs"], ["passed"] * 3),
        "exit_status": 0,
    }
    report_path = interim / "pytest-claims-docs.json"
    marker = receipts.claims_driver_binding(path, manifest)
    receipts.publish(interim / "driver.started", marker)
    receipts.publish(report_path, report)
    receipts.finish_claims_group(path, interim, manifest, "claims-docs", 0, 0)
    original = receipts.reconcile_claims(path, interim, "interim")
    assert original["final_disposition"] == "open"
    declaration = next(gap for gap in original["gaps"] if gap["input"] == "july-declaration")
    assert declaration == {
        "input": "july-declaration",
        "locator": "CLAIMS integrated wire.json",
        "reason": "integrated_packaged_declaration_replay_pending",
        "owner": "CLAIMS implementation lead",
        "next_condition": (
            "authorized_integrated_wheel_replay_undeclared_unsupported_declaration_and_obsolete_task_parameter"
        ),
    }
    assert any("evidence/july-storage.json" in gap.get("missing", []) for gap in original["gaps"])
    with pytest.raises(receipts.ReceiptError, match="claims_mode"):
        receipts.reconcile_claims(path, final, "final")
    final_path = manifests / "final.json"
    final_nodes = dict(manifest["nodes"])
    for group, selectors in receipts.CLAIMS_FINAL_SELECTORS.items():
        _, cases, _ = receipts.claims_observation_contract(group)
        final_nodes[group] = sorted(set(selectors) | set(cases))
    final_nodes["claims-tools"] = sorted(receipts.CLAIMS_TOOLS_NODES)
    final_nodes["claims-measure-controls"] = sorted(
        receipts.measure_control_nodes("measure-controls")
    )
    final_nodes["claims-controls"] = sorted(
        f"tests/test_mcp_protocol_receipts.py::{name}"
        for name in (
            "test_claims_reconcile_controls",
            "test_claims_installed_declaration_controls",
            "test_claims_matrix_wrong_group_and_missing_witness",
        )
    )
    monkeypatch.setattr(
        receipts,
        "TASKS_COLLECTION_SHA256",
        {
            name: receipts.projection_digest(final_nodes[f"claims-{name}"])
            for name in receipts.TASKS_OBSERVATIONS
        },
    )
    final_manifest = {
        **manifest,
        "mode": "final",
        "nonce": "4" * 32,
        "replay": None,
        "nodes": final_nodes,
    }
    receipts.publish(final_path, final_manifest)
    assert receipts.reconcile_claims(final_path, final, "final", preflight_only=True) == {
        "measure_docs": False,
    }
    assert not list(final.iterdir())
    receipts.publish(
        final / "driver.started", receipts.claims_driver_binding(final_path, final_manifest)
    )
    receipts.publish(
        final / report_path.name,
        {
            **report,
            "binding": receipts.claims_report_binding(
                final_path,
                final_manifest,
                "claims-docs",
            ),
        },
    )
    receipts.finish_claims_group(final_path, final, final_manifest, "claims-docs", 0, 0)
    receipts.run_claims_replay(final_path, final, final_manifest)
    assert receipts.load(final / "replay.status")["exit_status"] is None
    # A passing controls report cannot establish witness removal without installed replay.
    group = "claims-controls"
    receipts.publish(
        final / f"pytest-{group}.json",
        {
            **report,
            "binding": receipts.claims_report_binding(final_path, final_manifest, group),
            "cases": dict.fromkeys(final_nodes[group], ["passed"] * 3),
        },
    )
    receipts.finish_claims_group(final_path, final, final_manifest, group, 0, 0)
    final_inventory = receipts.reconcile_claims(final_path, final, "final")
    assert set(final_inventory["reports"]) == {"claims-docs"}
    assert any(
        gap["locator"] == group and gap["reason"] == "claims_controls_replay_required"
        for gap in final_inventory["gaps"]
    )
    assert final_inventory["final_disposition"] == "open"
    assert any(gap["input"] == "final-replay" for gap in final_inventory["gaps"])
    # A passing report remains on disk, but a failed audit/removal voids its credit.
    scratch = final / "pytest-scratch.control"
    scratch.mkdir(mode=0o700)
    (scratch / "forbidden.log").touch(mode=0o600)
    with pytest.raises(receipts.ReceiptError, match="^fixture_diagnostic_sink$"):
        receipts.clean_pytest_scratch(final, scratch)
    assert not scratch.exists()
    (final / "completion-claims-docs.json").unlink()
    receipts.finish_claims_group(final_path, final, final_manifest, "claims-docs", 0, 1)
    failed = receipts.reconcile_claims(final_path, final, "final")
    assert "claims-docs" not in failed["reports"]
    assert any(
        gap["locator"] == "claims-docs" and gap["reason"] == "required_group_cleanup_failed"
        for gap in failed["gaps"]
    )
    for field, substitute in (
        ("nonce", "4" * 32),
        ("mode", "final"),
        ("group", "claims-docs-measure-original"),
        ("argv_sha256", "f" * 64),
        ("original_manifest_sha256", "a" * 64),
    ):
        report_path.unlink()
        receipts.publish(
            report_path, {**report, "binding": {**report["binding"], field: substitute}}
        )
        with pytest.raises(receipts.ReceiptError, match="claims_pytest_report"):
            receipts.reconcile_claims(path, interim, "interim")
    report_path.unlink()
    receipts.publish(report_path, report)
    assert receipts.reconcile_claims(path, interim, "interim") == original
    receipts.publish(interim / "compatibility.json", {**original, "final_disposition": "pass"})
    with pytest.raises(receipts.ReceiptError, match="claims_published_inventory"):
        receipts.reconcile_claims(path, interim, "interim")


@pytest.mark.parametrize(
    "mutation",
    [
        "promoted-claim",
        "promoted-parity",
        "changed-history",
        "forged-owner",
        "changed-case",
    ],
)
def test_claims_dated_scope_controls(tmp_path, mutation):
    checkout = Path(receipts.__file__).resolve().parents[1]
    names = list(receipts.CLAIMS_DOCS)
    seal = checkout / receipts.CLAIMS_TASKS
    names.extend(str(path.relative_to(checkout)) for path in seal.iterdir() if path.is_file())
    for name in names:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((checkout / name).read_bytes())
    receipts.claims_docs(tmp_path)
    receipts.claims_tasks(tmp_path)
    if mutation in {"promoted-claim", "promoted-parity", "changed-history"}:
        path = tmp_path / receipts.CLAIMS_EVALUATION
        before, after = {
            "promoted-claim": ("Open packaged declaration replay", "Verified in production"),
            "promoted-parity": ("| injected_handler |", "| packaged_stdio |"),
            "changed-history": ("2026-05-04", "2026-05-05"),
        }[mutation]
        path.write_text(path.read_text().replace(before, after, 1))
        with pytest.raises(receipts.ReceiptError, match="claims_docs_(projection|history)"):
            receipts.claims_docs(tmp_path)
    else:
        path = (
            tmp_path
            / receipts.CLAIMS_TASKS
            / ("README.md" if mutation == "forged-owner" else "task-case-index.json")
        )
        path.write_bytes(path.read_bytes() + b"\n")
        with pytest.raises(receipts.ReceiptError, match="claims_tasks_(owner|sealed_receipt)"):
            receipts.claims_tasks(tmp_path)


def test_claims_history_unavailable_is_typed() -> None:
    with pytest.raises(receipts.ReceiptError, match="^claims_history_unavailable$"):
        receipts.claims_git("show", "-s", "0" * 40)


def test_claims_installed_declaration_controls() -> None:
    manifest = {
        key: "fixture"
        for key in (
            "phase",
            "nonce",
            "owner",
            "verifier_revision",
            "source_revision",
            "lock_sha256",
            "fixture_sha256",
            "config_sha256",
            "wheel_sha256",
            "platform",
        )
    }
    manifest["phase"] = "CLAIMS"
    observations = []
    frames = []
    for index, (case, caps, task, variant) in enumerate(
        (
            ("july_tasks_undeclared", {}, None, "ordinary"),
            (
                "july_tasks_unsupported_declaration",
                {"extensions": {"io.modelcontextprotocol/tasks": {}}},
                None,
                "unsupported_declaration",
            ),
            ("july_tasks_obsolete_param", {}, {"ttl": 60000}, "obsolete_task"),
        ),
        1,
    ):
        frame = {
            "method": "tools/call",
            "operation": "search_code",
            "mode": "sync",
            "variant": variant,
            "sent": index,
            "received": index,
            "pid": 41,
            "elapsed_ns": 1,
            "commit_count": 0,
            "envelope": "tool_result",
            "outcome": "hit",
            "shape": {"isError": False, "text": "json", "structured": True},
            "outcome_id": "CLAIMS.search_code.sync.hit",
        }
        frame["sha256"] = receipts.projection_digest(frame["shape"])
        frames.append(frame)
        observations.append(
            {
                "case_id": case,
                "evidence_kind": "packaged_stdio",
                "session": "july_declarations",
                "request": {
                    "offer": "2026-07-28",
                    "client": {"name": "wire-probe", "version": "0"},
                    "capabilities": caps,
                    "task_present": task is not None,
                    "task": task,
                },
                "response": {
                    "resultType": "complete",
                    "server": {"name": "code-index-mcp-fast-search", "version": "1.6.0"},
                    "text_matches": True,
                    "fixture_hit": True,
                    "task_free": True,
                },
            }
        )

    def check() -> None:
        for index, (observation, frame) in enumerate(zip(observations, frames), 1):
            observation.pop("observation_id", None)
            observation["frame_sha256"] = receipts.projection_digest(frame)
            observation["observation_id"] = receipts.projection_digest(
                [
                    receipts.binding(manifest),
                    observation,
                ]
            )
            receipts._verify_frame(frame, "tools/call", index, "july_declarations", 41)
        receipts.verify_claims_declarations(
            {
                "sessions": {"july_declarations": {"frames": frames}},
                "declarations": observations,
            },
            manifest,
            "1.6.0",
        )

    check()
    declared = observations[1]["request"]
    for substitute in (observations[0]["request"], observations[2]["request"]):
        observations[1]["request"] = substitute
        with pytest.raises(receipts.ReceiptError, match="^claims_declaration_observation$"):
            check()
    observations[1]["request"] = declared
    removed = observations.pop(1)
    with pytest.raises(receipts.ReceiptError, match="^claims_declaration_cases$"):
        receipts.verify_claims_declarations(
            {
                "sessions": {"july_declarations": {"frames": frames}},
                "declarations": observations,
            },
            manifest,
            "1.6.0",
        )
    observations.insert(1, removed)
    frames[1]["received"] = 3
    with pytest.raises(receipts.ReceiptError, match="^frame_correlation$"):
        check()
    frames[1]["received"] = 2
    observations[1]["response"]["resultType"] = "task"
    with pytest.raises(receipts.ReceiptError, match="^claims_declaration_observation$"):
        check()
    observations[1]["response"]["resultType"] = "complete"
    check()


def test_claims_ordinary_pmcp_withholding(tmp_path, monkeypatch) -> None:
    export = tmp_path / "export"
    export.mkdir(mode=0o700)
    source = "a" * 40
    monkeypatch.setattr(
        receipts,
        "claims_landing",
        lambda _: {
            "reviewed_revision": source,
            "landed_revision": "b" * 40,
        },
    )
    before = tmp_path / "before.json"
    after = export / "pmcp-after-tools.json"
    identity = {
        key: "a" * 64
        for key in (
            "lock_sha256",
            "wheel_sha256",
            "config_sha256",
            "gateway_wheel_sha256",
            "gateway_entrypoint_sha256",
        )
    }
    for path, checkpoint in ((before, "before"), (after, "after-tools")):
        receipts.publish(
            path,
            {
                **identity,
                "source_revision": source,
                "schema": "mcp_protocol_pmcp.v1",
                "checkpoint": checkpoint,
            },
        )
    before_digest, after_digest = receipts.digest(before), receipts.digest(after)
    monkeypatch.setattr(receipts, "TOOLS_ORIGINAL_BEFORE_SHA256", before_digest)
    index = list(range(373))
    real_projection = receipts.projection_digest

    def project(value):
        if value == index:
            return "c45e3a0d7ba2c9d6c763b195a983a643458c3f988e8360e4577d1be3a426e9ee"
        return real_projection(value)

    monkeypatch.setattr(receipts, "projection_digest", project)

    # The separate PMCP checker tests exercise its full schema. This control
    # exercises custody and restoration independently of the private originals.
    def verify(path, expected, checkpoint, *, require_ingress):
        assert not require_ingress
        receipt = receipts.load(path)
        assert receipt["checkpoint"] == checkpoint
        assert expected == {**identity, "source_revision": source}
        return {"projection_sha256": real_projection(receipt)}

    monkeypatch.setattr(receipts, "verify_pmcp_checkpoint", verify)
    outcomes = {
        "source_revision": source,
        "scope": "full_suite",
        "case_index": index,
        "witness_sha256": {},
        "pmcp_before_sha256": before_digest,
        "pmcp_after_sha256": after_digest,
    }
    for name, field in {
        "tools-pytest.json": "pytest_sha256",
        "pmcp-supplement-before.json": "pmcp_retrospective_baseline_sha256",
        "pmcp-supplement-after-tools.json": "pmcp_supplement_candidate_sha256",
        "pmcp-supplement-comparison.json": "pmcp_supplement_comparison_sha256",
        "index_it_mcp-1.6.0-py3-none-any.whl": "wheel_sha256",
    }.items():
        path = export / name
        receipts.publish(path, {"fixture": name})
        outcomes[field] = receipts.digest(path)
    receipts.publish(export / "tool-outcomes.json", outcomes)
    intact, missing = receipts.claims_tools(tmp_path, str(before))
    assert missing == []
    assert intact["ordinary_pmcp_intake"] == "retained_evidence_checked"
    for withheld in ((before,), (after,), (before, after)):
        saved = {path: path.read_bytes() for path in withheld}
        for path in withheld:
            path.unlink()
        result, missing = receipts.claims_tools(tmp_path, str(before))
        assert missing == [
            name
            for path, name in ((after, after.name), (before, "original pmcp-before.json"))
            if path in withheld
        ]
        assert result["witness_count"] == intact["witness_count"] - len(withheld)
        assert result["ordinary_pmcp_intake"] == "retained_evidence_partial"
        for path, checkpoint in ((before, "before"), (after, "after-tools")):
            witness = result["ordinary_pmcp"][checkpoint]
            assert witness["bytes_verified"] is (path not in withheld)
            assert witness["projection_verified"] is (path not in withheld)
        for path, body in saved.items():
            path.write_bytes(body)
            path.chmod(0o600)
        assert receipts.claims_tools(tmp_path, str(before)) == (intact, [])
    after.write_bytes(b"{}")
    with pytest.raises(receipts.ReceiptError, match="^claims_tools_witness_digest$"):
        receipts.claims_tools(tmp_path, str(before))


def test_claims_nonancestor_is_distinct_from_missing_history(monkeypatch) -> None:
    history = b"false"

    def git(command, **kwargs):
        if command[2] == "merge-base":
            raise subprocess.CalledProcessError(1, command)
        assert command[2:] == ["rev-parse", "--is-shallow-repository"]
        return history + b"\n"

    monkeypatch.setattr(receipts.subprocess, "check_output", git)
    with pytest.raises(receipts.ReceiptError, match="^claims_landing_not_ancestor$"):
        receipts.claims_git("merge-base", "--is-ancestor", "a" * 40, "b" * 40)
    history = b"true"
    with pytest.raises(receipts.ReceiptError, match="^claims_history_unavailable$"):
        receipts.claims_git("merge-base", "--is-ancestor", "a" * 40, "b" * 40)


def test_claims_tasks_row_scope() -> None:
    checkout = Path(receipts.__file__).resolve().parents[1]
    index = json.loads((checkout / receipts.CLAIMS_TASKS / "task-case-index.json").read_bytes())[
        "cases"
    ]
    scopes = receipts.claims_tasks_row_references(checkout)
    pmcp = scopes["tasks-pmcp"]["case_positions"]
    assert not {60, 69, 79, 100} & set(pmcp)
    assert all(
        index[i]["protocol"] == receipts.PMCP_PROTOCOL
        and index[i]["evidence_kind"] == "pmcp_consumer"
        and {"gateway", "backend_0"} <= index[i]["witness_ids"].keys()
        for i in pmcp
    )
    assert not {24, 25, 102} & set(scopes["tasks-wire"]["case_positions"])
    assert {24, 25, 102} <= set(scopes["tasks-storage-registry"]["case_positions"])
    assert scopes["tasks-direct-july"]["case_positions"] == [60, 69, 79, 100]
    assert scopes["tasks-directory-parity"]["case_positions"] == [31]
    assert scopes["tasks-locked-summary-parity"]["case_positions"] == [107]
    assert scopes["tasks-packaged-comparator"]["case_positions"] == [36]


def test_claims_matrix_wrong_group_and_missing_witness(tmp_path, monkeypatch, capsys) -> None:
    tmp_path.chmod(0o700)
    operational = (
        os.getenv("MCP_PROTOCOL_PHASE") == "CLAIMS"
        and os.getenv("MCP_PROTOCOL_PYTEST_INVOCATION") == "claims-controls"
    )
    if not operational:
        monkeypatch.setenv("MCP_PROTOCOL_PHASE", "CLAIMS")
        monkeypatch.setenv("MCP_CLAIMS_MODE", "final")
        monkeypatch.setenv("MCP_PROTOCOL_PYTEST_INVOCATION", "claims-wire")
        monkeypatch.setenv("MCP_PROTOCOL_EVIDENCE_ROOT", str(tmp_path))
        assert not receipts.tools_matrix_invocation()
        assert not list(tmp_path.iterdir())
        return

    source = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    manifest_path = Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"])
    before = set(source.iterdir())
    assert not receipts.tools_matrix_invocation()
    assert set(source.iterdir()) == before
    manifest = receipts.load(manifest_path)
    assert manifest["replay"] is not None, "claims_controls_replay_required"

    # Copy only persisted evidence. The original passing report and the pinned
    # frozen rows remain byte-identical throughout the reconciliation control.
    with tempfile.TemporaryDirectory(prefix="claims-control.", dir=source.parent) as directory:
        root = Path(directory)
        for path in sorted(before):
            if path.is_file():
                shutil.copy2(path, root / path.name)
                (root / path.name).chmod(0o600)
        passing = root / "pytest-claims-tools.json"
        report_sha = receipts.digest(passing)
        intact = receipts.reconcile_claims(manifest_path, root, "final")
        assert intact["integrated_matrix"]["rows"] == 373
        july = next(row for row in intact["rows"] if row["case"] == "july-declaration")
        wire = Path(manifest["replay"]["manifest"]).with_name("wire.json")
        wire_sha = receipts.digest(wire)
        if manifest["schema"] == "mcp_claims_run.v2":
            # The controls report is still pending. Only the independent replay
            # can be verified here, and the December 3 row must remain open.
            assert july["date"] == "2026-12-03" and july["intake"] == "open"
            assert "verified_receipt" not in july and "current_rows" not in intact
            installed = intact["integrated_wire"]
            capture = receipts.load(wire)
            assert installed["sha256"] == wire_sha
            assert installed["versions"] == capture["probe"]["versions"]
            assert installed["observations"] == {
                entry["case_id"]: entry["observation_id"] for entry in capture["declarations"]
            }
            assert set(installed["observations"]) == set(receipts.CLAIMS_DECLARATIONS)
            assert len(set(installed["observations"].values())) == 3
        else:
            assert july["verified_receipt"] == wire_sha
            assert july["client"] == "Raw STDIO wire-probe/0"
            assert july["evidence_tier"] == "installed wheel"
            assert july["verdict"] == "Three correlated synchronous complete fixture hits"
            assert receipts.load(wire)["probe"]["versions"]["index-it-mcp"] in july["runtime"]
        witness = root / min(receipts.CLAIMS_MATRIX_WITNESSES)
        witness.unlink()
        with pytest.raises(receipts.ReceiptError, match="^claims_matrix_witness_missing$"):
            receipts.reconcile_claims(manifest_path, root, "final")
        assert receipts.digest(passing) == report_sha
        shutil.copy2(source / witness.name, witness)
        assert receipts.reconcile_claims(manifest_path, root, "final") == intact

        # Attempt the genuine installed driver against the already-used sibling,
        # with a fresh CLAIMS nonce. Rebind a genuine completed group's reports to
        # exercise preservation without modifying the operational evidence.
        fresh = {**manifest, "nonce": os.urandom(16).hex()}
        fresh_path = tmp_path / "final.json"
        receipts.publish(fresh_path, fresh)
        group = "claims-docs"
        report = receipts.load(root / f"pytest-{group}.json")
        retained = {"driver.started", f"pytest-{group}.json"}
        for path in root.iterdir():
            path.unlink()
        receipts.publish(root / "driver.started", receipts.claims_driver_binding(fresh_path, fresh))
        receipts.publish(
            root / f"pytest-{group}.json",
            {
                **report,
                "binding": receipts.claims_report_binding(fresh_path, fresh, group),
            },
        )
        assert {path.name for path in root.iterdir()} == retained
        receipts.finish_claims_group(fresh_path, root, fresh, group, 0, 0)
        receipts.run_claims_replay(fresh_path, root, fresh)
        assert "CLAIMS installed replay failed (claims_replay_root_used)" in capsys.readouterr().out
        assert receipts.load(root / "replay.status")["exit_status"] == 1
        assert receipts.digest(wire) == wire_sha
        rejected = receipts.reconcile_claims(fresh_path, root, "final")
        assert set(rejected["reports"]) == {group}
        assert "integrated_wire" not in rejected
        assert any(gap["reason"] == "integrated_packaged_replay_failed" for gap in rejected["gaps"])
