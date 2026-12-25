"""Project pytest results to allowlisted protocol evidence."""

from __future__ import annotations

import logging
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

from scripts import protocol_receipts
from scripts.protocol_receipts import (
    MEASURE_CASES,
    MEASURE_SELECTORS,
    PYTEST_INVOCATIONS,
    PYTEST_OPTIONS,
    TASKS_SELECTORS,
    TESTS,
    TOOLS_NODE_WITNESSES,
    TOOLS_REQUIRED_NODES,
    TOOLS_SELECTORS,
    ReceiptError,
    binding,
    digest,
    invocation_selectors,
    load,
    private,
    publish,
    tasks_matrix_nodes,
    tools_verifier_binding,
    verify_test_observation,
)

if (
    os.getenv("MCP_PROTOCOL_COLLECTION")
    or os.getenv("MCP_PROTOCOL_RUN_MANIFEST")
    or os.getenv("MCP_TOOLS_RUN_MANIFEST")
    or os.getenv("MCP_CLAIMS_REPORT_MANIFEST")
):
    verifier = Path(__file__).resolve().parents[1]
    if (
        Path(__file__) != verifier / "tests/mcp_protocol_case_report.py"
        or Path(protocol_receipts.__file__) != verifier / "scripts/protocol_receipts.py"
        or Path(sys.modules["tests"].__file__) != verifier / "tests/__init__.py"
    ):
        raise ReceiptError("pytest_module_origin")

    class _DiscardFileDiagnostics(logging.FileHandler):
        def __init__(self, filename, *args, **kwargs):
            super().__init__(os.devnull, *args, **kwargs)

    logging.FileHandler = _DiscardFileDiagnostics


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    if os.getenv("MCP_PROTOCOL_COLLECTION"):
        name = os.environ["MCP_PROTOCOL_PYTEST_INVOCATION"]
        groups = {
            "TASKS": TASKS_SELECTORS,
            "CLAIMS": {
                **protocol_receipts.claims_selectors("final"),
                "claims-progress": protocol_receipts.CLAIMS_PROGRESS,
            },
        }
        selectors = groups.get(os.getenv("MCP_PROTOCOL_PHASE"), {}).get(name)
        protocol_receipts.require(
            selectors
            and config.option.collectonly
            and config.invocation_params.args == PYTEST_OPTIONS + ("--collect-only",) + selectors
            and config.inipath == verifier / "pytest.ini"
            and config.rootpath == verifier,
            "collection_invocation",
        )
        config.pluginmanager.register(CollectionReport(name), "protocol-collection")
        return
    if os.getenv("MCP_PROTOCOL_PHASE") == "CLAIMS" and os.getenv("MCP_CLAIMS_REPORT_MANIFEST"):
        config.pluginmanager.register(ClaimsCaseReport(config), "claims-case-report")
        terminal = config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            config.pluginmanager.unregister(terminal)
        return
    if (
        os.getenv("MCP_PROTOCOL_PHASE") == "TOOLS"
        and os.getenv("MCP_TOOLS_RUN_MANIFEST")
        and not os.getenv("MCP_PROTOCOL_RUN_MANIFEST")
    ):
        if (
            config.invocation_params.args != PYTEST_OPTIONS + TOOLS_SELECTORS
            or config.inipath != verifier / "pytest.ini"
            or config.rootpath != verifier
        ):
            raise ReceiptError("tools_pytest_invocation")
        config.pluginmanager.register(ToolsCaseReport(), "tools-case-report")
        terminal = config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            config.pluginmanager.unregister(terminal)
        return
    if os.getenv("MCP_PROTOCOL_RUN_MANIFEST"):
        name = os.getenv("MCP_PROTOCOL_PYTEST_INVOCATION")
        if (
            name in (PYTEST_INVOCATIONS | MEASURE_SELECTORS)
            and config.invocation_params.args == (PYTEST_OPTIONS + invocation_selectors(name))
            and (config.inipath != verifier / "pytest.ini" or config.rootpath != verifier)
        ):
            raise ReceiptError("pytest_config_origin")
        manifest = load(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]))
        if manifest["phase"] == "TASKS":
            if (
                name not in TASKS_SELECTORS
                or config.invocation_params.args != PYTEST_OPTIONS + TASKS_SELECTORS[name]
                or config.inipath != verifier / "pytest.ini"
                or config.rootpath != verifier
                or os.getenv("MCP_PROTOCOL_CHECKPOINT") != "after-tasks"
                or os.getenv("MCP_TOOLS_RUN_MANIFEST")
            ):
                raise ReceiptError("tasks_pytest_invocation")
            report = TasksCaseReport(name, manifest)
        else:
            report = MeasureReport() if manifest["phase"] == "MEASURE" else CaseReport()
        config.pluginmanager.register(report, "protocol-case-report")
        terminal = config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            config.pluginmanager.unregister(terminal)


class CollectionReport:
    """Emit only a digest in disposable scratch, never an execution receipt."""

    def __init__(self, name: str) -> None:
        self.name = name

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        protocol_receipts.require(not items, "collection_deselected")

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        nodes = sorted(item.nodeid for item in session.items)
        protocol_receipts.require(nodes and len(nodes) == len(set(nodes)), "collection_inventory")
        publish(
            Path(os.environ["MCP_PROTOCOL_COLLECTION"]),
            {
                "group": self.name,
                "nodes_sha256": protocol_receipts.projection_digest(nodes),
            },
        )


class ClaimsCaseReport:
    def __init__(self, config):
        self.name = os.environ["MCP_PROTOCOL_PYTEST_INVOCATION"]
        self.root = Path(os.environ["MCP_CLAIMS_REPORT_ROOT"])
        path = Path(os.environ["MCP_CLAIMS_REPORT_MANIFEST"])
        mode = os.environ.get("MCP_CLAIMS_MODE", "interim")
        manifest = protocol_receipts.admit_claims(path, self.root, mode)
        selectors = protocol_receipts.claims_selectors(mode, manifest)
        protocol_receipts.require(
            self.name in selectors
            and config.invocation_params.args == PYTEST_OPTIONS + selectors[self.name]
            and config.inipath == verifier / "pytest.ini"
            and config.rootpath == verifier
            and not os.getenv("MCP_PROTOCOL_CHECKPOINT")
            and not os.getenv("MCP_TOOLS_RUN_MANIFEST")
            and not os.getenv("MCP_TASKS_RUN_MANIFEST"),
            "claims_pytest_invocation",
        )
        marker = load(self.root / "driver.started")
        protocol_receipts.require(
            marker == {"manifest_sha256": digest(path), "mode": mode},
            "claims_report_marker",
        )
        run_manifest, evidence_root = path, self.root
        if self.name == "claims-docs-measure-original":
            original, gap = protocol_receipts.claims_original(
                "measure", manifest["originals"]["measure"]
            )
            protocol_receipts.require(
                original is not None and gap is None, "claims_measure_original_missing"
            )
            evidence_root = original / "evidence"
            run_manifest = evidence_root / "run.json"
        protocol_receipts.require(
            os.environ.get("MCP_PROTOCOL_RUN_MANIFEST") == str(run_manifest)
            and os.environ.get("MCP_PROTOCOL_EVIDENCE_ROOT") == str(evidence_root),
            "claims_report_read_binding",
        )
        if self.name in {"claims-tools", "claims-measure-storage", "claims-progress"}:
            _, candidate = protocol_receipts.verify_claims_installed_replay(manifest)
            protocol_receipts.require(
                all(
                    os.environ.get(f"MCP_PROTOCOL_{key.upper()}") == candidate[key]
                    for key in ("wheel", "wheel_sha256", "install_root")
                ),
                "claims_pytest_install_binding",
            )
        if self.name == "claims-tools":
            protocol_receipts.require(
                all(
                    not ((self.root / name).exists() or (self.root / name).is_symlink())
                    for name in protocol_receipts.CLAIMS_MATRIX_WITNESSES
                ),
                "claims_matrix_root_used",
            )
        self.binding = protocol_receipts.claims_report_binding(path, manifest, self.name)
        self.property, self.observation_cases, self.verify_observation = (
            protocol_receipts.claims_observation_contract(self.name, manifest)
        )
        self.observations = {}
        self.nodes = manifest["nodes"][self.name]
        self.cases = {}
        self.failures = {}

    def pytest_collection_finish(self, session):
        protocol_receipts.require(
            sorted(item.nodeid for item in session.items) == self.nodes, "claims_collected_nodes"
        )

    def pytest_deselected(self, items):
        protocol_receipts.require(not items, "claims_deselected_nodes")

    def pytest_runtest_logreport(self, report):
        phases = self.cases.setdefault(report.nodeid, [])
        protocol_receipts.require(
            len(phases) < 3 and report.when == ("setup", "call", "teardown")[len(phases)],
            "claims_pytest_phases",
        )
        outcome = "xpass" if hasattr(report, "wasxfail") else report.outcome
        phases.append(outcome)
        if outcome != "passed":
            crash = getattr(report.longrepr, "reprcrash", None)
            line = getattr(crash, "lineno", None)
            self.failures.setdefault(protocol_receipts.projection_digest(report.nodeid), {})[
                report.when
            ] = {
                "line": line if type(line) is int and line > 0 else None,
                "outcome": outcome,
            }
        if report.when == "call" and report.nodeid in self.observation_cases:
            values = [value for key, value in report.user_properties if key == self.property]
            protocol_receipts.require(len(values) <= 1, "claims_duplicate_observation")
            value = values[0] if values else None
            self.verify_observation(report.nodeid, value)
            self.observations[report.nodeid] = value

    def pytest_sessionfinish(self, session, exitstatus):
        if self.failures:
            publish(
                self.root / f"failure-{self.name}.json",
                {
                    "schema": "mcp_claims_failure_index.v1",
                    "binding": self.binding,
                    "exit_status": int(exitstatus),
                    "failures": self.failures,
                },
            )
        if exitstatus != 0:
            return
        protocol_receipts.require(
            self.cases == dict.fromkeys(self.nodes, ["passed"] * 3), "claims_executed_nodes"
        )
        publish(
            self.root / f"pytest-{self.name}.json",
            {
                "schema": "mcp_claims_pytest.v1",
                "binding": self.binding,
                "cases": self.cases,
                "exit_status": 0,
                **(
                    {"witness_sha256": protocol_receipts.claims_matrix_witnesses(self.root)}
                    if self.name == "claims-tools"
                    else {}
                ),
                **(
                    {"observations": self.observations}
                    if self.name not in protocol_receipts.CLAIMS_SELECTORS
                    else {}
                ),
            },
        )


class ToolsCaseReport:
    def __init__(self):
        self.cases = {}
        self.collected = []
        self.binding = tools_verifier_binding()
        self.root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        self.witnesses = {}
        self.unexpected_failures = {}

    def pytest_deselected(self, items):
        if items:
            raise ReceiptError("tools_pytest_deselection")

    def pytest_collection_finish(self, session):
        self.collected = sorted(item.nodeid for item in session.items)
        if len(self.collected) != len(set(self.collected)):
            raise ReceiptError("tools_pytest_duplicate")
        self.cases = {node: {} for node in TOOLS_REQUIRED_NODES.intersection(self.collected)}

    def pytest_runtest_logreport(self, report):
        phases = self.cases.get(report.nodeid)
        if phases is None:
            if report.failed:
                # Keep only identifiers already present in the collected inventory.
                # Assertion details and captured output can contain fixture data.
                node = protocol_receipts.projection_digest(report.nodeid)
                location = getattr(getattr(report.longrepr, "reprcrash", None), "lineno", None)
                line = location if type(location) is int and location > 0 else None
                self.unexpected_failures.setdefault(node, {})[report.when] = line
            return
        if report.when in phases:
            phases[report.when] = "duplicate"
        else:
            phases[report.when] = "xfail" if hasattr(report, "wasxfail") else report.outcome
        filename = TOOLS_NODE_WITNESSES.get(report.nodeid)
        if report.when == "call" and phases["call"] == "passed" and filename is not None:
            self.witnesses[filename] = digest(private(self.root / filename))

    def pytest_sessionfinish(self, session, exitstatus):
        if self.unexpected_failures:
            publish(
                self.root / "tools-unexpected-failures.json",
                {
                    "schema": "mcp_protocol_tools_failure_index.v1",
                    "binding": self.binding,
                    "failed": self.unexpected_failures,
                },
            )
        manifest = Path(os.environ["MCP_TOOLS_RUN_MANIFEST"])
        publish(
            self.root / "tools-pytest.json",
            {
                "schema": "mcp_protocol_tools_pytest.v2",
                "manifest_sha256": digest(manifest),
                "binding": self.binding,
                "exit_status": int(exitstatus),
                "collected": self.collected,
                "cases": self.cases,
                "witness_sha256": self.witnesses,
            },
        )


class TasksCaseReport:
    def __init__(self, name, manifest):
        self.name = name
        self.manifest = manifest
        self.root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        self.collected = []
        self.cases = {}
        self.witnesses = {}
        self.observations = {}
        self.failures = {}

    def pytest_deselected(self, items):
        if items:
            raise ReceiptError("tasks_pytest_deselection")

    def pytest_collection_finish(self, session):
        self.collected = sorted(item.nodeid for item in session.items)
        if len(self.collected) != len(set(self.collected)):
            raise ReceiptError("tasks_pytest_duplicate")
        protocol_receipts.require(
            protocol_receipts.projection_digest(self.collected)
            == protocol_receipts.tasks_collection_pins(self.manifest)[self.name],
            "tasks_pytest_collection",
        )
        required = (
            tasks_matrix_nodes().intersection(self.collected)
            if self.name == "installed-tools-matrix"
            else self.collected
        )
        self.cases = {node: {} for node in required}

    def pytest_runtest_logreport(self, report):
        if report.failed:
            location = getattr(getattr(report.longrepr, "reprcrash", None), "lineno", None)
            line = location if type(location) is int and location > 0 else None
            node = protocol_receipts.projection_digest(report.nodeid)
            self.failures.setdefault(node, {})[report.when] = line
        if report.nodeid not in self.cases:
            return
        phases = self.cases[report.nodeid]
        phases[report.when] = (
            "duplicate"
            if report.when in phases
            else "xfail" if hasattr(report, "wasxfail") else report.outcome
        )
        if report.when != "call" or phases["call"] != "passed":
            return
        filename = (
            "pmcp-after-tasks.json"
            if self.name == "pmcp-after-tasks"
            else TOOLS_NODE_WITNESSES.get(report.nodeid)
        )
        if filename is not None:
            self.witnesses[filename] = digest(private(self.root / filename))
        observations = [
            value for key, value in report.user_properties if key == "tasks_observation"
        ]
        if observations:
            if len(observations) != 1:
                raise ReceiptError("tasks_duplicate_observation")
            protocol_receipts.verify_tasks_observation(report.nodeid, observations[0])
            self.observations[report.nodeid] = observations[0]

    def pytest_sessionfinish(self, session, exitstatus):
        if self.failures:
            publish(
                self.root / f"{self.name}-failures.json",
                {
                    "schema": "mcp_protocol_tasks_failure_index.v1",
                    "failed": self.failures,
                },
            )
        publish(
            self.root / f"{self.name}-pytest.json",
            {
                "schema": "mcp_protocol_tasks_pytest.v1",
                "binding": binding(self.manifest),
                "manifest_sha256": digest(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"])),
                "invocation": self.name,
                "exit_status": int(exitstatus),
                "collected": self.collected,
                "cases": self.cases,
                "witness_sha256": self.witnesses,
                "observations": self.observations,
            },
        )


class CaseReport:
    def __init__(self):
        self.cases = {}
        self.collected = set()
        self.expected = {
            node: (kind, case_id)
            for kind, cases in TESTS.items()
            for case_id, node in cases.items()
        }

    def pytest_deselected(self, items):
        self.collected.update(item.nodeid for item in items)

    def pytest_collection_finish(self, session):
        self.collected.update(item.nodeid for item in session.items)
        chosen = {item.nodeid for item in session.items}
        for node in self.collected & self.expected.keys():
            kind, case_id = self.expected[node]
            self.cases[node] = {
                "case_id": case_id,
                "evidence_kind": kind,
                "nodeid": node,
                "selected": node in chosen,
                "outcome": "missing",
                "polarity": "negative_control" if kind == "checker_control" else "positive",
                "observation": None,
            }

    def pytest_runtest_logreport(self, report):
        case = self.cases.get(report.nodeid)
        if case is None:
            return
        if hasattr(report, "wasxfail"):
            case["outcome"] = "xfail"
        elif report.failed or report.skipped:
            case["outcome"] = report.outcome
        elif report.when == "call" and case["outcome"] == "missing":
            observation = dict(report.user_properties).get("wire_observation")
            try:
                verify_test_observation(case["case_id"], observation)
            except ReceiptError, KeyError, TypeError:
                case["outcome"] = "invalid_observation"
            else:
                case["observation"] = observation
                case["outcome"] = "passed"

    def pytest_sessionfinish(self, session, exitstatus):
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        manifest = load(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]))
        name = os.getenv("MCP_PROTOCOL_PYTEST_INVOCATION")
        valid = name in PYTEST_INVOCATIONS and session.config.invocation_params.args == (
            PYTEST_OPTIONS + invocation_selectors(name)
        )
        publish(
            root / f"pytest-{name if valid else uuid.uuid4().hex}.json",
            {
                "schema": "mcp_protocol_pytest.v1",
                "binding": binding(manifest),
                "invocation": name if valid else "unbound",
                "selectors": list(invocation_selectors(name)) if valid else [],
                "exit_status": int(exitstatus),
                "cases": [self.cases[node] for node in sorted(self.cases)],
            },
        )


class MeasureReport:
    def __init__(self):
        self.observations = {}
        self.name = os.environ["MCP_PROTOCOL_PYTEST_INVOCATION"]
        self.control_cases = {}

    def pytest_collection_finish(self, session):
        if self.name not in protocol_receipts.MEASURE_CONTROL_GROUPS:
            return
        expected = protocol_receipts.measure_control_nodes(self.name)
        self.control_cases = {item.nodeid: {} for item in session.items if item.nodeid in expected}

    def pytest_runtest_logreport(self, report):
        if report.nodeid in self.control_cases:
            outcomes = self.control_cases[report.nodeid]
            outcome = "xfail" if hasattr(report, "wasxfail") else report.outcome
            outcomes[report.when] = outcome if report.when not in outcomes else "duplicate"
        if report.nodeid not in MEASURE_CASES:
            return
        if report.failed or report.skipped or hasattr(report, "wasxfail"):
            self.observations[report.nodeid] = None
        elif report.when == "call" and report.nodeid not in self.observations:
            value = dict(report.user_properties).get("measure_observation")
            try:
                protocol_receipts.verify_measure_case(report.nodeid, value)
            except ReceiptError, KeyError, TypeError:
                value = None
            self.observations[report.nodeid] = value

    def pytest_sessionfinish(self, session, exitstatus):
        name = self.name
        if session.config.invocation_params.args != PYTEST_OPTIONS + invocation_selectors(name):
            raise ReceiptError("measure_selectors")
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        manifest = load(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]))
        if name in protocol_receipts.MEASURE_CONTROL_GROUPS:
            publish(
                root / f"pytest-{name}.json",
                {
                    "schema": "mcp_protocol_measure_controls.v1",
                    "binding": binding(manifest),
                    "invocation": name,
                    "cases": self.control_cases,
                    "exit_status": int(exitstatus),
                },
            )
            return
        original = os.environ["MCP_PROTOCOL_MEASURE_MODE"] == "original"
        publish(
            root / ("july-storage.json" if original else "pytest-measure-storage.json"),
            {
                "schema": "mcp_protocol_july_storage.v2",
                "binding": binding(manifest),
                "cases": self.observations,
                "exit_status": int(exitstatus),
                "invocation": "original" if original else "replay",
                "captured_ns": time.time_ns(),
            },
        )
