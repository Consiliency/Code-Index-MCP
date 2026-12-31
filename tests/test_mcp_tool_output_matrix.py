"""Source controls for the output schemas emitted by the locked SDK."""

import asyncio
import json
import os
import sqlite3
import subprocess
import threading
from collections import Counter
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from mcp.shared.exceptions import MCPError
from mcp.types import TaskMetadata

from mcp_server.cli import stdio_runner
from mcp_server.cli.task_reindex import run_reindex_task
from mcp_server.cli.task_write_summaries import run_write_summaries_task
from mcp_server.config.settings import Settings
from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexing.summarization import (
    ChunkWriter,
    ComprehensiveChunkWriter,
    FileBatchSummarizer,
    LazyChunkWriter,
)
from mcp_server.plugins.plugin_factory import PluginFactory
from mcp_server.setup.semantic_preflight import SemanticWriteBlocker
from mcp_server.storage import git_index_manager
from mcp_server.storage.git_index_manager import _GENERATION_HISTORY_FILE
from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import grammar_cache, semantic_indexer
from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry
from scripts.installed_runtime_smoke import SOURCE, TOKEN, environment, prepare
from scripts.protocol_receipts import (
    TOOLS_INSTALLED_SUMMARY_REFUSALS,
    TOOLS_OWNER_REPLACEMENT_BOUNDARIES,
    ReceiptError,
    digest,
    load,
    projection_digest,
    publish,
    read_tools_injected_effect,
    tools_case_projection,
    tools_matrix_invocation,
    verify_historical_tools_injected_effect,
    verify_tools_cancelled_owner_replacement,
    verify_tools_installed_summary_refusal,
    verify_tools_output_schema,
    verify_tools_readiness_witness,
    verify_tools_reindex_file_outcomes,
    verify_tools_reindex_owner_replacement,
    verify_tools_scope_refusals,
    verify_tools_search_refusals,
    verify_tools_shared_dispatch_witness,
    verify_tools_summary_zero_work,
    verify_tools_worker_shapes,
)
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head
from tests.mcp_tool_effect_evidence import frame_link, open_effect_wire, project_payload, tool_frame
from tests.smoke.test_mcp_pmcp_consumer import open_wire
from tests.test_issue_145_serve_during_rebuild import _RebuildStarter, _seed_chunk
from tests.test_mcp2_stdio_wire import MODERN_META, _connected
from tests.test_mcptasks_write_summaries import _FakeTask

CATALOG = (
    "symbol_lookup",
    "search_code",
    "get_status",
    "list_plugins",
    "reindex",
    "write_summaries",
    "summarize_sample",
    "handshake",
)


def assert_single_match(schema: dict, payload: dict) -> None:
    verify_tools_output_schema(schema, payload)


def assert_ready_misses(symbol: dict, search: dict, query: str) -> None:
    assert symbol["result"] == "not_found" and symbol["symbol"] == query
    assert symbol["readiness"]["state"] == "ready"
    assert search["results"] == [] and search["query"] == query


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_search_serializes_degraded_and_served_stale_metadata(tmp_path, monkeypatch, era):
    """Read the published SQLite generation through SDK calls during a real rebuild."""
    query = "fixture_alpha_value"
    repo, repo_id = build_temp_repo(
        tmp_path, "search-metadata", seed_files={"alpha.py": f"def {query}():\n    return 1\n"}
    )
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    with boot_test_server(tmp_path, [repo]) as backend:
        resolver = backend.repo_resolver
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", resolver)
        index = Path(backend.registry.get_repository(repo_id).index_path)
        with closing(sqlite3.connect(index)) as database:
            database.execute(
                "INSERT OR REPLACE INTO index_config (config_key, config_value) VALUES (?, ?)",
                (
                    "grammar_degradation",
                    json.dumps(
                        {
                            "version": 1,
                            "languages": {"rust": {"grammars": ["rust"], "deferred_files": 3}},
                        }
                    ),
                ),
            )
            database.commit()
        indexed = git_head(repo)
        cases = {}
        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            listed = (await wire.result("tools/list", metadata))["tools"]
            schemas = {tool["name"]: tool["outputSchema"] for tool in listed}

            async def call(name, variant, arguments, *, error=False):
                frame = await wire.request(
                    "tools/call",
                    {
                        **metadata,
                        "name": name,
                        "arguments": {
                            "repository": str(repo),
                            **arguments,
                        },
                    },
                )
                method, request_id, reply_frame = wire.responses[-1]
                assert method == "tools/call" and reply_frame == frame
                reply = frame["result"]
                payload = reply["structuredContent"]
                assert (
                    reply["isError"] is error and json.loads(reply["content"][0]["text"]) == payload
                )
                assert_single_match(schemas[name], payload)
                record = tool_frame("source", request_id, frame, schemas[name])
                for key in ("current_commit", "last_indexed_commit"):
                    value = payload.get("readiness", {}).get(key)
                    if value:
                        record[f"{key}_sha256"] = projection_digest(value)
                if rebuild := payload.get("readiness", {}).get("rebuild"):
                    record["rebuild_target_sha256"] = projection_digest(rebuild["target_commit"])
                cases[f"tools.{name}.sync.{variant}"] = record
                return payload

            degraded = await call("search_code", "degraded", {"query": query})
            assert degraded["query"] == query and degraded["coverage"]["state"] == "degraded"
            assert degraded["coverage"]["unavailable_languages"] == ["rust"]
            assert (
                degraded["coverage"]["deferred_files"] == 3 and degraded["coverage"]["remediation"]
            )
            matching = sum(Path(hit["file"]).name == "alpha.py" for hit in degraded["results"])
            assert matching > 0
            cases["tools.search_code.sync.degraded"]["fixture_file_hits"] = matching
            definition = await call("symbol_lookup", "definition", {"symbol": query})
            assert definition["symbol"] == query
            assert Path(definition["defined_in"]).name == "alpha.py" and definition["line"] == 1
            miss = await call("symbol_lookup", "degraded_miss", {"symbol": "MissingFixtureSymbol"})
            assert miss["result"] == "not_found" and miss["readiness"]["state"] == "ready"
            assert miss["coverage"] == degraded["coverage"]

            (repo / "beta.py").write_text("def fixture_beta_value():\n    return 2\n")
            git(repo, "add", "beta.py")
            git(repo, "commit", "-m", "Extend fixture")
            target = git_head(repo)
            unavailable = await call("search_code", "unavailable", {"query": query}, error=True)
            assert unavailable["code"] == "index_unavailable"
            assert unavailable["safe_fallback"] == "native_search" and unavailable["query"] == query
            assert unavailable["readiness"]["current_commit"] == target
            assert unavailable["readiness"]["last_indexed_commit"] == indexed
            assert unavailable["remediation"] == unavailable["readiness"]["remediation"]

            manager = resolver._index_manager
            original_checkpoint = manager._rebuild_checkpoint
            reached, release = threading.Event(), threading.Event()

            def checkpoint(stage):
                if stage == "before_publish":
                    reached.set()
                    assert release.wait(20)
                return original_checkpoint(stage)

            monkeypatch.setattr(manager, "_rebuild_checkpoint", checkpoint)
            rebuild = asyncio.create_task(asyncio.to_thread(manager.sync_repository_index, repo_id))
            try:
                assert await asyncio.to_thread(reached.wait, 20)
                stale = await call("search_code", "served_stale", {"query": query})
                assert stale["query"] == query and stale["readiness"]["state"] == "stale_commit"
                assert stale["readiness"]["last_indexed_commit"] == indexed
                assert stale["readiness"]["current_commit"] == target
                assert stale["readiness"]["rebuild"]["target_commit"] == target
                assert stale["readiness"]["rebuild"]["in_progress"] is True
                assert indexed[:12] in stale["note"] and target[:12] in stale["note"]
                assert any(Path(hit["file"]).name == "alpha.py" for hit in stale["results"])
                assert Path(stale["readiness"]["index_path"]) == index
                definition = await call("symbol_lookup", "served_stale", {"symbol": query})
                assert (
                    definition["symbol"] == query and definition["readiness"] == stale["readiness"]
                )
                assert Path(definition["defined_in"]).name == "alpha.py"
            finally:
                release.set()
                synced = await rebuild
            assert synced.action in {"incremental_update", "full_index"}
            assert resolver.classify(repo).last_indexed_commit == target
    if tools_matrix_invocation():
        evidence = {
            "schema": "mcp_protocol_tools_readiness.v1",
            "fixture": "seeded_sqlite_live_rebuild",
            "evidence_kind": "injected_handler",
            "protocol": era,
            "cases": cases,
            "schemas": {name: schemas[name] for name in ("search_code", "symbol_lookup")},
            "previous_commit_sha256": projection_digest(indexed),
            "target_commit_sha256": projection_digest(target),
        }
        evidence["projection_sha256"] = projection_digest(evidence)
        verify_tools_readiness_witness(evidence, era)
        publish(
            Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"]) / f"tools-readiness-{era}.json", evidence
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_tool_scope_and_sqlite_refusals(tmp_path, monkeypatch, era):
    roots = tmp_path / "allowed"
    repo, _ = build_temp_repo(roots, "scope-a")
    other, _ = build_temp_repo(roots, "scope-b")
    outside = tmp_path / "outside"
    outside.mkdir()
    not_present = repo / "missing.py"
    unregistered = roots / "unregistered.py"
    unregistered.write_text("pass\n", encoding="utf-8")
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    cases = {}
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            update_session=lambda session: None,
        ),
    )
    with boot_test_server(tmp_path, [repo, other]) as backend:
        # boot_test_server restores this on exit. monkeypatch would undo later and
        # put back the server's own value, leaking it into the next tests.
        os.environ["MCP_ALLOWED_ROOTS"] = str(roots)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            listed = (await wire.result("tools/list", metadata))["tools"]
            schemas = {tool["name"]: tool["outputSchema"] for tool in listed}

            async def refusal(name, arguments, variant):
                frame = await wire.request(
                    "tools/call", {**metadata, "name": name, "arguments": arguments}
                )
                _, request_id, observed = wire.responses[-1]
                assert frame == observed
                reply = frame["result"]
                payload = reply["structuredContent"]
                assert (
                    reply["isError"] is True and json.loads(reply["content"][0]["text"]) == payload
                )
                assert_single_match(schemas[name], payload)
                cases[f"tools.{name}.sync.{variant}"] = tool_frame(
                    "source", request_id, frame, schemas[name]
                )
                return payload

            for name, arguments in (
                ("symbol_lookup", {"symbol": "missing", "repository": str(outside)}),
                ("search_code", {"query": "fixture", "repository": str(outside)}),
                ("reindex", {"repository": str(outside)}),
                ("write_summaries", {"repository": str(outside)}),
                ("summarize_sample", {"paths": [str(outside)]}),
            ):
                assert (await refusal(name, arguments, "outside_allowed_roots"))[
                    "code"
                ] == "path_outside_allowed_roots"
            for name, scope in (("reindex", "path"), ("summarize_sample", "paths")):
                foreign = str(other / "placeholder.py")
                explicit = [foreign] if scope == "paths" else foreign
                result = await refusal(
                    name, {"repository": str(repo), scope: explicit}, "conflicting_scope"
                )
                assert result["code"] == "conflicting_path_and_repository"
            assert (
                await refusal(
                    "summarize_sample",
                    {
                        "paths": [str(repo / "placeholder.py"), str(other / "placeholder.py")],
                    },
                    "conflicting_paths",
                )
            )["code"] == "conflicting_path_and_repository"
            assert (
                await refusal(
                    "reindex",
                    {
                        "repository": str(repo),
                        "path": str(not_present),
                    },
                    "missing_path",
                )
            )["error"] == "Path not found"
            assert (
                await refusal(
                    "reindex",
                    {
                        "repository": str(repo),
                        "path": str(unregistered),
                    },
                    "outside_selected_repository",
                )
            )["code"] == "path_outside_selected_repository"
            invalid = await refusal(
                "symbol_lookup",
                {"symbol": "missing", "repository": "unknown-scope"},
                "unknown_repository",
            )
            assert invalid["code"] == "index_unavailable"
            assert invalid["safe_fallback"] == "native_search"
            for name in ("reindex", "write_summaries", "summarize_sample"):
                payload = await refusal(
                    name, {"repository": "unknown-scope"}, "unregistered_repository"
                )
                assert payload["code"] == "unregistered_repository"
                assert payload["results"] == [] and payload["readiness"]["ready"] is False
                assert payload["mutation_performed" if name == "reindex" else "persisted"] is False
            assert (await refusal("symbol_lookup", {"symbol": ""}, "empty_symbol"))[
                "error"
            ] == "Missing parameter"

            resolution_calls = []

            def lost_generation(selector):
                resolution_calls.append(selector)
                return None

            with monkeypatch.context() as fault:
                fault.setattr(backend.repo_resolver, "resolve_ready", lost_generation)
                for name in (
                    "symbol_lookup",
                    "search_code",
                    "reindex",
                    "write_summaries",
                    "summarize_sample",
                ):
                    arguments = {
                        "repository": str(repo),
                        **{
                            "symbol_lookup": {"symbol": "fixture"},
                            "search_code": {"query": "fixture"},
                        }.get(name, {}),
                    }
                    resolution_calls.clear()
                    result = await refusal(name, arguments, "generation_unavailable")
                    assert (
                        result["code"] == "index_unavailable"
                        and result["safe_fallback"] == "native_search"
                    )
                    # Only the read-only queries resolve the repository once more.
                    runs = 2 if name in {"symbol_lookup", "search_code"} else 1
                    assert resolution_calls == [str(repo)] * runs, name

            monkeypatch.setattr(stdio_runner, "_repo_resolver", None)
            monkeypatch.setattr(stdio_runner, "sqlite_store", None)
            for name in ("write_summaries", "summarize_sample"):
                assert (await refusal(name, {}, "missing_sqlite"))[
                    "error"
                ] == "sqlite_store not initialized"
            monkeypatch.setattr(stdio_runner, "_lazy_summarizer", None)
            for name in ("write_summaries", "summarize_sample"):
                assert (await refusal(name, {}, "backend_unavailable"))[
                    "error"
                ] == "Summarization not available"
    if tools_matrix_invocation():
        evidence = {
            "schema": "mcp_protocol_tools_scope_refusals.v1",
            "protocol": era,
            "fixture": "sdk_stdio_scoped_repositories",
            "evidence_kind": "injected_handler",
            "schemas": {
                name: schemas[name]
                for name in (
                    "symbol_lookup",
                    "search_code",
                    "reindex",
                    "write_summaries",
                    "summarize_sample",
                )
            },
            "cases": cases,
        }
        evidence["projection_sha256"] = projection_digest(evidence)
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        verify_tools_scope_refusals(evidence, era)
        publish(root / f"tools-scope-refusals-{era}.json", evidence)


def reindex_generation_state(registry_path: Path, repo_id: str) -> dict:
    record = RepositoryRegistry(registry_path).get(repo_id)
    readiness = ReadinessClassifier.classify_registered(record)
    selected = Path(record.index_path)
    files = set(Path(record.index_location, "generations").glob("*.db"))
    if selected.is_file():
        files.add(selected)
    return {
        "reason": record.staleness_reason,
        "readiness": readiness.state.value,
        "queryable": readiness.queryable,
        "selected_generation_sha256": projection_digest(record.index_generation),
        "selected_file_sha256": projection_digest(str(selected)),
        "generation_files_sha256": sorted(projection_digest(str(path)) for path in files),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_reindex_serializes_file_failure_safely(tmp_path, monkeypatch, era):
    repo, repo_id = build_temp_repo(
        tmp_path,
        "file-failure",
        seed_files={"placeholder.py": "def fixture_value():\n    return 42\n"},
    )
    directory = repo / "nested"
    directory.mkdir()
    git(repo, "mv", "placeholder.py", "nested/placeholder.py")
    git(repo, "commit", "-qm", "Seed scoped fixture")
    source = directory / "placeholder.py"
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    entered = []
    cases = {}
    storage = {}
    sentinel = "private-stage-diagnostic"
    with boot_test_server(tmp_path, [repo]) as backend:
        manager = backend.repo_resolver._index_manager
        checkpoint = manager._rebuild_checkpoint
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        monkeypatch.setattr(stdio_runner, "_git_index_manager", manager)

        def fail_file(context, target):
            assert context.staging and context.repo_id == repo_id and target == source
            entered.append("file_failed")
            raise RuntimeError(sentinel)

        def fail_directory(context, target, *, recursive):
            assert context.staging and target == directory and recursive
            entered.append("directory_failed")
            return {
                "indexed_files": 0,
                "failed_files": 0,
                "semantic_failed": 1,
                "semantic_error": sentinel,
            }

        def unchanged(context, target):
            assert context.staging and target == source
            entered.append("file_unchanged")
            return IndexResult(IndexResultStatus.SKIPPED_UNCHANGED, target, None, None)

        def fail_staging(stage):
            checkpoint(stage)
            if stage == "stage_created":
                entered.append(stage)
                raise RuntimeError(sentinel)

        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            listed = (await wire.result("tools/list", metadata))["tools"]
            schema = next(tool["outputSchema"] for tool in listed if tool["name"] == "reindex")

            async def observe(variant, arguments):
                case_id = f"tools.reindex.sync.{variant}"
                before = reindex_generation_state(backend.registry.registry_path, repo_id)
                frame = await wire.request(
                    "tools/call", {**metadata, "name": "reindex", "arguments": arguments}
                )
                after = reindex_generation_state(backend.registry.registry_path, repo_id)
                assert sentinel not in json.dumps(frame)
                case = tool_frame("source", wire.responses[-1][1], frame, schema)
                if case["payload"].get("cause") == "partial_index_failure":
                    payload = frame["result"]["structuredContent"]
                    verify_tools_output_schema(
                        schema,
                        payload,
                        malformed=({}, {**payload, "mutation_performed": False}),
                    )
                cases[case_id] = case
                storage[case_id] = {"before": before, "after": after}

            whole = {"repository": str(repo)}
            with monkeypatch.context() as patches:
                patches.setattr(backend.dispatcher, "index_file", unchanged)
                await observe("file_unchanged", {"path": str(source)})

            committed = source.read_bytes()
            with monkeypatch.context() as patches:
                patches.setattr(manager, "_rebuild_checkpoint", fail_staging)
                source.write_bytes(committed + b"\n# dirty control\n")
                try:
                    await observe("staged_stale_source", whole)
                finally:
                    source.write_bytes(committed)
                await observe("staged_ready_failed", whole)
                # The untouched index still serves. A file put in its place does not.
                published = Path(backend.registry.get(repo_id).index_path)
                copy = published.with_name("replacement.tmp")
                copy.write_bytes(published.read_bytes())
                copy.replace(published)
                await observe("scoped_recovery_refused", {"path": str(source)})
                await observe("staged_failed", whole)
            await observe("staged_recovered", whole)

            with monkeypatch.context() as patches:
                patches.setattr(backend.dispatcher, "index_file", fail_file)
                await observe("file_failed", {"path": str(source)})
            await observe("staged_recovered_after_file", whole)
            with monkeypatch.context() as patches:
                patches.setattr(backend.dispatcher, "index_directory", fail_directory)
                await observe("directory_failed", {"path": str(directory)})

    evidence = {
        "schema": "mcp_protocol_tools_reindex_file.v4",
        "protocol": era,
        "fixture": "sdk_stdio_file_mutation",
        "evidence_kind": "injected_handler",
        "output_schema": schema,
        "cases": cases,
        "entered": entered,
        "storage": storage,
    }
    evidence["projection_sha256"] = projection_digest(evidence)
    verify_tools_reindex_file_outcomes(evidence, era)
    if tools_matrix_invocation():
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        publish(root / f"tools-reindex-file-{era}.json", evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
@pytest.mark.parametrize("boundary", TOOLS_OWNER_REPLACEMENT_BOUNDARIES)
async def test_reindex_reports_owner_replacement(tmp_path, monkeypatch, era, boundary):
    repo, repo_id = build_temp_repo(
        tmp_path, "owner-replacement", seed_files={"placeholder.py": "def fixture(): return 42\n"}
    )
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    monkeypatch.setattr(stdio_runner, "_gate", None)
    with boot_test_server(tmp_path, [repo]) as backend:
        manager = backend.repo_resolver._index_manager
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        monkeypatch.setattr(stdio_runner, "_git_index_manager", manager)

        def read_registry():
            return RepositoryRegistry(backend.registry.registry_path).get(repo_id)

        original = read_registry()
        generations = Path(original.index_location, "generations")
        history_path = generations / _GENERATION_HISTORY_FILE

        def read_disk():
            return (
                {p.stem for p in generations.glob("*.db")},
                (
                    json.loads(history_path.read_text())["generations"]
                    if history_path.exists()
                    else {}
                ),
            )

        before_databases, before_history = read_disk()
        replacements = []

        def replace_owner():
            assert backend.registry.unregister_repository(repo_id)
            assert backend.registry.register_repository(str(repo)) == repo_id
            replacements.append(read_registry())

        begin = manager.registry.begin_generation_mutation
        checkpoint = manager._rebuild_checkpoint

        def replace_before_admission(*args, **kwargs):
            replace_owner()
            return begin(*args, **kwargs)

        def replace_before_publication(stage):
            checkpoint(stage)
            if stage == "before_publish":
                replace_owner()

        history_fault = boundary.endswith("_fault")
        malformed_history = boundary.endswith("_malformed_history")
        if malformed_history:
            generations.mkdir(exist_ok=True)
            history_path.write_text(
                json.dumps(
                    {
                        "version": git_index_manager._GENERATION_HISTORY_VERSION,
                        "generations": ["malformed"],
                    }
                )
            )
        history_reads = []

        def read_fault(path):
            assert path == history_path
            history_reads.append(path)
            raise RecursionError("history-read fixture")

        if history_fault:
            monkeypatch.setattr(git_index_manager, "_read_generation_history", read_fault)
        if boundary == "admission":
            monkeypatch.setattr(
                manager.registry, "begin_generation_mutation", replace_before_admission
            )
        else:
            monkeypatch.setattr(manager, "_rebuild_checkpoint", replace_before_publication)

        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            listed = (await wire.result("tools/list", metadata))["tools"]
            schema = next(tool["outputSchema"] for tool in listed if tool["name"] == "reindex")
            arguments = (
                {"path": str(repo / "placeholder.py")}
                if boundary.startswith("file_")
                else {"repository": str(repo)}
            )
            reply = await wire.request(
                "tools/call", {**metadata, "name": "reindex", "arguments": arguments}
            )
            case = tool_frame("source", wire.responses[-1][1], reply, schema)

        assert len(replacements) == 1
        current = read_registry()
        assert current.registration_id != original.registration_id
        assert current == replacements[0]
        databases, history = read_disk()
        if history_fault:
            assert len(history_reads) == 2
        if malformed_history:
            assert history == ["malformed"]
            history = before_history
        history_recorded = not (history_fault or malformed_history)
        payload = case["payload"]
        assert case["is_error"] is True
        assert_single_match(schema, payload)
        assert payload["code"] == "reindex_failed"
        if boundary == "admission":
            assert (databases, history) == (before_databases, before_history)
            assert payload["mutation_performed"] is False
            assert "failed_database_retained" not in payload
        else:
            (failed_generation,) = databases - before_databases
            assert set(history) - set(before_history) == (
                {failed_generation} if history_recorded else set()
            )
            if history_recorded:
                assert history[failed_generation]["state"] == "failed"
            with closing(
                sqlite3.connect(
                    (generations / f"{failed_generation}.db").as_uri() + "?mode=ro", uri=True
                )
            ) as connection:
                assert connection.execute("SELECT count(*) FROM files").fetchone()[0] > 0
            assert payload["cause"] == "repository_owner_changed"
            assert payload["mutation_performed"] is True
            assert payload["generation_published"] is False
            assert payload["registry_failure_recorded"] is False
            assert payload["failed_database_retained"] is True
            assert payload["failed_history_recorded"] is history_recorded
            verify_tools_output_schema(
                schema,
                payload,
                malformed=(
                    {**payload, "mutation_performed": False},
                    {**payload, "generation_published": True},
                    {**payload, "registry_failure_recorded": True},
                    {
                        **payload,
                        "failed_database_retained": False,
                        "failed_history_recorded": False,
                    },
                    {**payload, "hint": "Run a full rebuild."},
                ),
            )

        observation = {
            "schema": "mcp_protocol_tools_reindex_owner_replacement.v1",
            "protocol": era,
            "fixture": "sdk_stdio_owner_replacement",
            "evidence_kind": "injected_handler",
            "boundary": boundary,
            "output_schema": schema,
            "case": case,
            "history_read_faults": len(history_reads),
            "malformed_history_preserved": malformed_history,
            "replacement_preserved": current == replacements[0],
            "databases_added": len(databases - before_databases),
            "failed_entries_added": sum(
                history[key]["state"] == "failed" for key in set(history) - set(before_history)
            ),
        }
        observation["projection_sha256"] = projection_digest(observation)
        verify_tools_reindex_owner_replacement(observation, era, boundary)
        if tools_matrix_invocation():
            root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
            publish(root / f"tools-reindex-owner-{era}-{boundary}.json", observation)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["file", "directory"])
async def test_cancelled_reindex_reports_owner_replacement(tmp_path, monkeypatch, scope):
    repo, repo_id = build_temp_repo(
        tmp_path, "cancelled-owner", seed_files={"fixture.py": "def fixture(): return 42\n"}
    )
    target = repo / "nested"
    target.mkdir()
    git(repo, "mv", "fixture.py", "nested/fixture.py")
    git(repo, "commit", "-m", "Nest the fixture")
    if scope == "file":
        target /= "fixture.py"
    registry = MCPTaskRegistry()
    entered = threading.Event()
    cancellation_accepted = threading.Event()

    with boot_test_server(tmp_path, [repo]) as backend:
        monkeypatch.setattr(stdio_runner, "_gate", None)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        monkeypatch.setattr(
            stdio_runner, "_git_index_manager", backend.repo_resolver._index_manager
        )
        monkeypatch.setattr(stdio_runner, "_task_registry", registry)
        request_cancellation = registry.request_cancellation

        async def mark_cancelled(*args, **kwargs):
            result = await request_cancellation(*args, **kwargs)
            cancellation_accepted.set()
            return result

        monkeypatch.setattr(registry, "request_cancellation", mark_cancelled)

        def read_registry():
            return RepositoryRegistry(backend.registry.registry_path).get(repo_id)

        original = read_registry()
        generations = Path(original.index_location, "generations")
        history_path = generations / _GENERATION_HISTORY_FILE
        before = set(generations.glob("*.db"))
        history_before = (
            json.loads(history_path.read_text())["generations"] if history_path.exists() else {}
        )
        replacements = []
        staged_paths = []

        def pause(stage):
            assert stage.staging
            staged_paths.extend(set(generations.glob("*.db")) - before)
            assert backend.registry.unregister_repository(repo_id)
            assert backend.registry.register_repository(str(repo)) == repo_id
            replacements.append(read_registry())
            entered.set()
            assert cancellation_accepted.wait(10)

        def index_file(stage, path):
            pause(stage)
            return IndexResult(IndexResultStatus.SKIPPED_UNCHANGED, path, None, None)

        def index_directory(stage, path, **kwargs):
            pause(stage)
            return {"indexed_files": 0, "cancelled": kwargs["cancel_check"]()}

        monkeypatch.setattr(backend.dispatcher, "index_file", index_file)
        monkeypatch.setattr(backend.dispatcher, "index_directory", index_directory)
        november = "2025-11-25"
        july = "2026-07-28"
        async with _connected(november, registry=registry, raw_stdio=True) as (wire, init):
            assert init["protocolVersion"] == november
            listing = await wire.result("tools/list", {})
            admission = await wire.result(
                "tools/call",
                {
                    "name": "reindex",
                    "arguments": {"path": str(target)},
                    "task": {"ttl": 60000},
                },
            )
            assert admission["task"]["status"] == "working"
            assert await asyncio.to_thread(entered.wait, 10)
            params = {"taskId": admission["task"]["taskId"]}
            acknowledgement = await wire.result("tasks/cancel", params)
            assert acknowledgement["taskId"] == params["taskId"]
            assert acknowledgement["status"] == "cancelled"
            assert (
                acknowledgement["statusMessage"]
                == "Cancellation requested; waiting for a safe stop point."
            )
            reply = await wire.request("tasks/result", params)
            request_id = wire.responses[-1][1]
            result = reply["result"]
            terminal = await wire.result("tasks/get", params)

        assert terminal["status"] == "cancelled"
        assert terminal == acknowledgement
        assert result["isError"] is False
        payload = result["structuredContent"]
        assert json.loads(result["content"][0]["text"]) == payload
        assert payload["path"] == str(target)
        assert payload["mode"] == ("file" if scope == "file" else "merge")
        assert payload["merge_note"] == "Reindex cancelled without publishing a generation."
        assert payload["cancelled"] is True
        assert payload["mutation_performed"] is True
        assert payload["generation_published"] is False
        assert payload["registry_failure_recorded"] is False
        assert payload["failed_database_retained"] is True
        assert payload["failed_history_recorded"] is True
        assert payload["cause"] == "repository_owner_changed"
        assert payload["hint"] == "Check the current repository status before retrying."
        assert read_registry() == replacements[0]
        assert original.registration_id != read_registry().registration_id
        (retained,) = set(generations.glob("*.db")) - before
        assert staged_paths == [retained]
        history_after = json.loads(history_path.read_text())["generations"]
        assert set(history_after) - set(history_before) == {retained.stem}
        assert history_after[retained.stem]["state"] == "failed"
        with closing(sqlite3.connect(retained.as_uri() + "?mode=ro", uri=True)) as connection:
            retained_file_rows = connection.execute("SELECT count(*) FROM files").fetchone()[0]
            assert retained_file_rows > 0

        async with _connected(None, raw_stdio=True) as (wire, _):
            assert (
                july
                in (await wire.result("server/discover", {"_meta": MODERN_META}))[
                    "supportedVersions"
                ]
            )
            july_listing = await wire.result("tools/list", {"_meta": MODERN_META})

        shapes = {}
        for era, catalog in ((november, listing), (july, july_listing)):
            schema = next(
                tool["outputSchema"] for tool in catalog["tools"] if tool["name"] == "reindex"
            )
            effect_fields = (
                "cause",
                "hint",
                "generation_published",
                "registry_failure_recorded",
                "failed_database_retained",
                "failed_history_recorded",
            )
            stripped = {key: value for key, value in payload.items() if key not in effect_fields}
            verify_tools_output_schema(
                schema,
                payload,
                malformed=(
                    {**payload, "mutation_performed": False},
                    {**payload, "generation_published": True},
                    {**payload, "registry_failure_recorded": True},
                    {
                        **payload,
                        "failed_database_retained": False,
                        "failed_history_recorded": False,
                    },
                    {**payload, "hint": "Run a full rebuild."},
                    *(
                        {key: value for key, value in payload.items() if key != field}
                        for field in effect_fields
                    ),
                    stripped,
                ),
            )
            assert_single_match(schema, {**stripped, "mutation_performed": False})
            assert_single_match(
                schema,
                {
                    **stripped,
                    "merge_note": "Cancellation observed after a mutation; published changes were not rolled back.",
                },
            )
            for flag in ("failed_database_retained", "failed_history_recorded"):
                assert_single_match(schema, {**payload, flag: False})
            shapes[era] = {
                "output_schema": schema,
                "case": tool_frame("source", request_id, reply, schema),
            }
        observation = {
            "schema": "mcp_protocol_tools_cancelled_owner_replacement.v1",
            "fixture": "sdk_stdio_cancelled_owner_replacement",
            "evidence_kind": "injected_handler",
            "scope": scope,
            "status": terminal["status"],
            "status_message": terminal["statusMessage"],
            "replacement_preserved": read_registry() == replacements[0],
            "databases_added": len(set(generations.glob("*.db")) - before),
            "retained_file_rows": retained_file_rows,
            "failed_entries_added": len(set(history_after) - set(history_before)),
            "shapes": shapes,
        }
        observation["projection_sha256"] = projection_digest(observation)
        catalogs = {era: {"reindex": row["output_schema"]} for era, row in shapes.items()}
        verify_tools_cancelled_owner_replacement(observation, scope, catalogs)
        for field, value in (("replacement_preserved", False), ("failed_entries_added", 0)):
            altered = {
                key: value for key, value in observation.items() if key != "projection_sha256"
            }
            altered[field] = value
            altered["projection_sha256"] = projection_digest(altered)
            with pytest.raises(ReceiptError, match="tools_cancelled_owner_storage"):
                verify_tools_cancelled_owner_replacement(altered, scope, catalogs)
        if tools_matrix_invocation():
            root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
            publish(root / f"tools-reindex-cancelled-owner-{scope}.json", observation)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["file", "unchanged", "cancelled_file", "cancelled_directory"])
async def test_known_reindex_task_payload_shapes(tmp_path, monkeypatch, variant):
    repo, repo_id = build_temp_repo(tmp_path, "reindex-task-shape")
    source = repo / "placeholder.py"
    registry = MCPTaskRegistry()
    owner = threading.Event()
    state = await registry.create_task(TaskMetadata(), owner=owner)
    task = _FakeTask(state.task_id)
    cancelled = variant.startswith("cancelled_")
    target = repo if variant == "cancelled_directory" else source
    entered = []
    with boot_test_server(tmp_path, [repo]) as backend:
        resolver = backend.repo_resolver
        context = resolver.resolve_ready(repo)
        before = reindex_generation_state(backend.registry.registry_path, repo_id)

        def index_file(current, path):
            entered.append("file")
            if cancelled:
                task.request_cancellation()
            status = (
                IndexResultStatus.INDEXED
                if variant == "file"
                else IndexResultStatus.SKIPPED_UNCHANGED
            )
            return IndexResult(status, path, None, None)

        def index_directory(current, path, *, recursive, progress_callback, cancel_check):
            entered.append("directory")
            assert current.staging and recursive and progress_callback and not cancel_check()
            task.request_cancellation()
            return {"cancelled": True}

        monkeypatch.setattr(backend.dispatcher, "index_file", index_file)
        monkeypatch.setattr(backend.dispatcher, "index_directory", index_directory)
        result = await run_reindex_task(
            task=task,
            registry=registry,
            dispatcher=backend.dispatcher,
            ctx=context,
            active_store=context.sqlite_store,
            target_path=target,
            requested_path=str(target),
            repo_resolver=resolver,
        )
        if cancelled:
            await registry.request_cancellation(
                state.task_id,
                status_message="Cancellation requested; waiting for a safe stop point.",
            )
        await registry.settle(state.task_id, owner, result)
        payload = result.structured_content
        after = reindex_generation_state(backend.registry.registry_path, repo_id)
        assert result.is_error is False
        assert json.loads(result.content[0].text) == payload
        assert entered == (["directory"] if target == repo else ["file"])
        assert payload["mode"] == ("merge" if target == repo else "file")
        assert payload["cancelled"] is cancelled
        if cancelled:
            assert payload["lexical_rows"] is None and payload["durable_files"] is None
            assert payload["merge_note"] == (
                "Reindex cancelled without publishing a generation. "
                "The previous index was not changed and stays in service."
            )
            assert after["readiness"] == "ready"
            assert payload["mutation_performed"] is True
            assert payload["generation_published"] is False
            assert payload["cause"] == after["reason"] == "partial_index_failure"
        else:
            assert payload["error"] is None
            assert payload["indexed_files"] == (1 if variant == "file" else 0)
        shapes = {}
        for era in ("2025-11-25", "2026-07-28"):
            discovery = era == "2026-07-28"
            metadata = {"_meta": MODERN_META} if discovery else {}
            async with _connected(
                None if discovery else era, registry=registry, raw_stdio=True
            ) as (wire, init):
                if discovery:
                    assert (
                        era in (await wire.result("server/discover", metadata))["supportedVersions"]
                    )
                else:
                    assert init["protocolVersion"] == era
                listed = (await wire.result("tools/list", metadata))["tools"]
                schema = next(tool["outputSchema"] for tool in listed if tool["name"] == "reindex")
                if cancelled:
                    verify_tools_output_schema(
                        schema,
                        payload,
                        malformed=({}, {**payload, "mutation_performed": False}),
                    )
                    if not discovery:
                        params = {"taskId": state.task_id}
                        visible = await wire.result("tasks/get", params)
                        assert visible["status"] == "cancelled"
                        assert (
                            visible["statusMessage"]
                            == "Cancellation requested; waiting for a safe stop point."
                        )
                        wire_result = await wire.result("tasks/result", params)
                        assert wire_result["isError"] is False
                        assert json.loads(wire_result["content"][0]["text"]) == payload
                        assert wire_result["structuredContent"] == payload
                else:
                    assert_single_match(schema, payload)
                shapes[era] = {
                    "output_schema": schema,
                    "payload": project_payload(schema, payload),
                    "is_error": result.is_error,
                    "text_matches": True,
                }
        observation = {
            "schema": "mcp_protocol_tools_worker_shape.v3",
            "case_id": f"tools.reindex.task_result.{variant}",
            "evidence_kind": "injected_handler",
            "fixture": "direct_reindex_worker",
            "exclusion": "shape_only_no_task_retrieval",
            "shapes": shapes,
            "storage_before": before,
            "storage_after": after,
        }
        observation["projection_sha256"] = projection_digest(observation)
        verify_tools_worker_shapes(
            observation,
            variant,
            {era: {"reindex": case["output_schema"]} for era, case in shapes.items()},
        )
        if tools_matrix_invocation():
            publish(
                Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
                / f"tools-reindex-worker-{variant}.json",
                observation,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
@pytest.mark.parametrize("name", ["write_summaries", "summarize_sample"])
@pytest.mark.parametrize("how", ["busy_lock", "rebuild_lock"])
@pytest.mark.parametrize("committed", [0, 1])
async def test_summary_refusal_counts_request_commits(
    tmp_path, monkeypatch, era, name, how, committed
):
    """Take the real writer fence during the selected provider call."""
    paths = ["alpha.py", "beta.py"][: committed + 1]
    repo, repo_id = build_temp_repo(
        tmp_path,
        "writer-refusal",
        seed_files={path: "def fixture_value():\n    return 1\n" for path in paths},
    )
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "standalone_local")
    for key in ("CEREBRAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            _get_model_name=lambda: "fixture",
            update_session=lambda session: None,
        ),
    )
    with boot_test_server(tmp_path, [repo]) as backend:
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        published = Path(backend.registry.get(repo_id).index_path)
        for path in paths:
            _seed_chunk(published, filename=path, chunk_id=path)
        competitor = _RebuildStarter(backend, repo_id, repo, how)
        offered = []

        async def provider(self, *args, **kwargs):
            chunks = next(
                value
                for value in (*args, *kwargs.values())
                if isinstance(value, list) and value and isinstance(value[0], dict)
            )
            [chunk] = chunks
            offered.append(chunk["chunk_id"])
            if len(offered) == committed + 1:
                competitor.start()
            return [SimpleNamespace(chunk_id=chunk["chunk_id"], summary="Request fixture summary.")]

        monkeypatch.setattr(FileBatchSummarizer, "_call_batch_api", provider)
        monkeypatch.setattr(FileBatchSummarizer, "_call_profile_batch_api", provider)
        monkeypatch.setattr(
            FileBatchSummarizer, "_get_model_name", lambda self, **kwargs: "fixture"
        )
        monkeypatch.setattr(ComprehensiveChunkWriter, "can_summarize", lambda self: True)

        def stored_keys():
            with closing(sqlite3.connect(published.as_uri() + "?mode=ro", uri=True)) as reader:
                return reader.execute(
                    "SELECT chunk_hash, summary_text FROM chunk_summaries"
                ).fetchall()

        assert stored_keys() == []
        try:
            async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
                if discovery:
                    assert (
                        era in (await wire.result("server/discover", metadata))["supportedVersions"]
                    )
                else:
                    assert init["protocolVersion"] == era
                listed = (await wire.result("tools/list", metadata))["tools"]
                schema = next(tool["outputSchema"] for tool in listed if tool["name"] == name)
                arguments = {"repository": str(repo)}
                if name == "summarize_sample":
                    arguments.update(paths=[str(repo / path) for path in paths], persist=True)
                frame = await wire.request(
                    "tools/call", {**metadata, "name": name, "arguments": arguments}
                )
                request_id = wire.responses[-1][1]
                reply = frame["result"]
        finally:
            competitor.stop()
        payload = reply["structuredContent"]
        assert_single_match(schema, payload)
        assert reply["isError"] is True and json.loads(reply["content"][0]["text"]) == payload
        assert payload["code"] == ("writer_busy" if how == "busy_lock" else "rebuild_in_progress")
        assert payload["retryable"] is True and payload["mutation_performed"] is bool(committed)
        assert payload["summaries_committed"] == committed
        assert sorted(offered) == paths
        assert stored_keys() == [(key, "Request fixture summary.") for key in offered[:committed]]
        if tools_matrix_invocation():
            witness = {
                "schema": "mcp_protocol_tools_writer_refusal.v1",
                "fixture": "sqlite_with_competing_writer",
                "evidence_kind": "injected_handler",
                "protocol": era,
                "tool": name,
                "committed": committed,
                "provider_calls": len(offered),
                "output_schema": schema,
                **tool_frame("source", request_id, frame, schema),
            }
            witness["projection_sha256"] = projection_digest(witness)
            root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
            publish(root / f"tools-writer-refusal-{era}-{name}-{how}-{committed}.json", witness)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_status_first_use_and_warm_semantic_leases(tmp_path, monkeypatch, era):
    """Count real scoped leases and generation setup with a local indexer double."""
    repo, repo_id = build_temp_repo(tmp_path, "status-effects")
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    operations = Counter()
    with boot_test_server(tmp_path, [repo]) as backend:
        registry = SemanticIndexerRegistry(backend.registry)
        generation = registry.generation_root(backend.registry.get_repository(repo_id))
        assert not generation.exists()
        original_lease = registry.lease

        def construct(**kwargs):
            assert Path(kwargs["metadata_file"]).parent == generation and generation.is_dir()
            operations["constructed"] += 1
            return SimpleNamespace(
                sqlite_store=kwargs["sqlite_store"],
                qdrant=SimpleNamespace(close=lambda: None),
            )

        @contextmanager
        def lease(*args, **kwargs):
            with original_lease(*args, **kwargs) as resource:
                operations["acquired"] += 1
                yield resource
            operations["released"] += 1

        def grammar_failure(**_):
            operations["grammar_attempted"] += 1
            raise RuntimeError("private-grammar-provider-detail")

        monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
        monkeypatch.setenv("MCP_WORKSPACE_ROOT", str(repo))
        monkeypatch.setattr(stdio_runner, "_gate", None)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        monkeypatch.setattr(backend.dispatcher, "_semantic_enabled", True)
        monkeypatch.setattr(backend.dispatcher, "_semantic_registry", registry)
        monkeypatch.setattr(semantic_indexer, "SemanticIndexer", construct)
        monkeypatch.setattr(registry, "lease", lease)
        monkeypatch.setattr(grammar_cache, "grammar_status", grammar_failure)
        try:
            async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
                if discovery:
                    assert (
                        era in (await wire.result("server/discover", metadata))["supportedVersions"]
                    )
                else:
                    assert init["protocolVersion"] == era
                tools = (await wire.result("tools/list", metadata))["tools"]
                schema = next(
                    tool["outputSchema"] for tool in tools if tool["name"] == "get_status"
                )
                assert not operations and not generation.exists()
                for attempt in (1, 2):
                    before = operations.copy()
                    reply = await wire.result(
                        "tools/call", {**metadata, "name": "get_status", "arguments": {}}
                    )
                    payload = reply["structuredContent"]
                    assert_single_match(schema, payload)
                    assert json.loads(reply["content"][0]["text"]) == payload
                    assert (
                        reply["isError"] is False
                        and payload["repositories"][0]["readiness"] == "ready"
                    )
                    assert payload["features"]["semantic_indexer_active"] is True
                    assert payload["grammars"]["state"] == "grammar_unavailable"
                    assert "private-grammar-provider-detail" not in json.dumps(reply)
                    delta = operations - before
                    assert delta["grammar_attempted"] == 1
                    assert delta["acquired"] == delta["released"] > 0
                    assert delta["constructed"] == (1 if attempt == 1 else 0)
                    assert generation.is_dir()
        finally:
            registry.shutdown()


@pytest.mark.asyncio
async def test_scoped_reindex_serializes_a_structured_semantic_blocker(tmp_path, monkeypatch):
    """Run the non-staged dispatcher producer behind a conditional resolver."""
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher

    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr(stdio_runner, "_gate", None)
    repo, _ = build_temp_repo(
        tmp_path, "fixture", seed_files={"sample.py": "def fixture_value(): return 42\n"}
    )
    blocker = SemanticWriteBlocker(
        code="qdrant_unreachable",
        message="Qdrant is unavailable",
        failing_checks=[{"name": "qdrant"}],
        remediation=["Restore Qdrant connectivity."],
    )
    preflight_calls = []

    def report(**kwargs):
        preflight_calls.append(True)
        return SimpleNamespace(
            to_dict=lambda: {
                "can_write_semantic_vectors": False,
                "blocker": blocker.to_dict(),
            }
        )

    with boot_test_server(tmp_path, [repo]) as backend:
        resolver = backend.repo_resolver
        context = resolver.resolve_ready(repo)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_git_index_manager", None)
        monkeypatch.setattr(
            stdio_runner,
            "_repo_resolver",
            SimpleNamespace(
                classify=resolver.classify,
                resolve=lambda _: context,
            ),
        )
        monkeypatch.setattr(EnhancedDispatcher, "_get_semantic_indexer", lambda *_: object())
        monkeypatch.setattr(EnhancedDispatcher, "_count_missing_summaries_for_paths", lambda *_: 0)
        monkeypatch.setattr("mcp_server.setup.semantic_preflight.run_semantic_preflight", report)
        async with _connected(raw_stdio=True) as (wire, _):
            listed = (await wire.result("tools/list"))["tools"]
            schema = next(tool["outputSchema"] for tool in listed if tool["name"] == "reindex")
            frame = await wire.request(
                "tools/call",
                {
                    "name": "reindex",
                    "arguments": {"path": str(repo)},
                },
            )
            reply = frame["result"]
            request_id = wire.responses[-1][1]
            with monkeypatch.context() as patch:
                failures = []

                def semantic_failure(*args, **kwargs):
                    failures.append(True)
                    return {"semantic_error": "private-directory-diagnostic", "semantic_failed": 1}

                patch.setattr(backend.dispatcher, "index_directory", semantic_failure)
                directory = await wire.request(
                    "tools/call",
                    {
                        "name": "reindex",
                        "arguments": {"path": str(repo)},
                    },
                )
                directory_result = directory["result"]
                directory_case = tool_frame("source", wire.responses[-1][1], directory, schema)
                assert failures == [True]
                assert directory_result["isError"] is False
                assert (
                    directory_result["structuredContent"]["semantic_error"]
                    == "Semantic indexing failed."
                )
                assert "private-directory-diagnostic" not in json.dumps(directory_result)
        body = reply["structuredContent"]
        assert reply["isError"] is False and json.loads(reply["content"][0]["text"]) == body
        assert preflight_calls == [True]
        assert body["semantic_stage"] == "blocked_preflight"
        assert body["semantic_blocked"] == 1 and body["semantic_blocker"] == blocker.to_dict()
        assert_single_match(schema, body)
        for invalid in (
            blocker.code,
            {"message": blocker.message},
            {
                **blocker.to_dict(),
                "can_write_semantic_vectors": True,
            },
        ):
            assert not Draft202012Validator(schema).is_valid({**body, "semantic_blocker": invalid})
        if tools_matrix_invocation():
            outcome = {
                "schema": "mcp_protocol_tools_injected_blocker.v1",
                "case_id": "tools.reindex.sync.scoped_semantic_blocker",
                "protocol": "2025-11-25",
                "evidence_kind": "injected_handler",
                "fixture": "nonstaged_resolver_with_semantic_preflight",
                "injections": ["nonstaged_resolver", "semantic_preflight"],
                "preflight_calls": len(preflight_calls),
                "semantic_stage": body["semantic_stage"],
                "semantic_blocked": body["semantic_blocked"],
                "blocker_code": body["semantic_blocker"]["code"],
                **tool_frame("source", request_id, frame, schema),
                "output_schema": schema,
                "directory_failure": directory_case,
            }
            outcome["projection_sha256"] = projection_digest(outcome)
            publish(
                Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
                / "tools-injected-reindex-blocker.json",
                outcome,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_source_unknown_name_escape(monkeypatch, era):
    monkeypatch.setenv("MCP_CLIENT_SECRET", "tools-fixture-secret")
    for attr in ("_gate", "_init_lock", "dispatcher", "sqlite_store", "initialization_error"):
        monkeypatch.setattr(stdio_runner, attr, None)
    setup_calls = []

    async def broken_setup():
        setup_calls.append("setup")
        raise RuntimeError("private-setup-failure")

    monkeypatch.setattr(stdio_runner, "initialize_services", broken_setup)
    modern = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if modern else {}
    unknown = {**metadata, "name": "private-unknown-tool", "arguments": {}}
    invalid = {**metadata, "name": "search_code", "arguments": {}}
    expected = {
        "code": -32602,
        "message": "Unknown tool",
        "data": {"available_tools": list(CATALOG)},
    }
    async with _connected(None if modern else era, raw_stdio=True) as (wire, _):
        listed = (await wire.result("tools/list", metadata))["tools"]
        assert tuple(tool["name"] for tool in listed) == CATALOG
        denied = await wire.result("tools/call", unknown)
        assert denied == await wire.result("tools/call", invalid)
        assert denied["structuredContent"]["code"] == "handshake_required"
        await wire.result(
            "tools/call",
            {
                **metadata,
                "name": "handshake",
                "arguments": {"secret": "tools-fixture-secret"},
            },
        )
        received = await wire.request("tools/call", unknown)
        assert received["error"] == expected and "result" not in received
        with pytest.raises(MCPError) as direct:
            await stdio_runner.call_tool(unknown["name"], {})
        assert direct.value.error.model_dump(exclude_none=True) == expected
        assert setup_calls == []
        invalid_result = await wire.result("tools/call", invalid)
        assert invalid_result["isError"] and "structuredContent" not in invalid_result
        assert setup_calls == []
        valid = await wire.result("tools/call", {**metadata, "name": "list_plugins"})
        assert valid["isError"] is True
        assert "private-setup" not in json.dumps(valid)
        assert setup_calls == ["setup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2024-11-05", "2025-03-26", "2025-11-25", "2026-07-28"])
async def test_installed_catalog_and_lexical_outcomes(tmp_path, era):
    if not tools_matrix_invocation():
        pytest.skip("requires the admitted TOOLS qualification environment")
    install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    entrypoint = install["entrypoint"]
    assert digest(Path(entrypoint)) == install["entrypoint_sha256"]
    assert digest(Path(install["wheel"])) == install["wheel_sha256"]
    env = environment(tmp_path)
    env.update(
        {
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            "PYTHON_DOTENV_DISABLED": "1",
            "PYTHONNOUSERSITE": "1",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
            "RAYON_NUM_THREADS": "2",
            "MCP_PROTOCOL_STARTUP_WITNESS": "1",
        }
    )
    # Registration and each server process use the same disposable repository.
    (tmp_path / "mcp_server.log").symlink_to(os.devnull)
    prepare(tmp_path, entrypoint)
    modern = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if modern else {}

    async def negotiate(wire):
        if modern:
            discovered = await wire.call("server/discover", metadata)
            assert era in discovered["result"]["supportedVersions"]
        else:
            assert await wire.initialize(era) == era

    cases = {}
    sessions = {}

    async def call(wire, name, arguments, *, expected_error=False, outcome):
        reply = await wire.call("tools/call", {**metadata, "name": name, "arguments": arguments})
        assert "error" not in reply
        result = reply["result"]
        assert result["isError"] is expected_error
        case_id = f"tools.{name}.sync.{outcome}"
        cases[case_id] = tool_frame(
            session,
            wire.sequence,
            reply,
            wire.session["catalog"][name],
        )
        if case_id in TOOLS_INSTALLED_SUMMARY_REFUSALS:
            verify_tools_installed_summary_refusal(
                case_id, cases[case_id], wire.session["catalog"][name]
            )
        return json.loads(result["content"][0]["text"]), result["structuredContent"]

    repo = tmp_path / "fixture"
    source = repo / "smoke.py"
    session = "cold"
    async with open_effect_wire(install, tmp_path, env) as cold:
        await negotiate(cold)
        await cold.list_schemas(metadata)
        sessions[session] = cold.session
        before, _ = await call(cold, "get_status", {}, outcome="cold")
        assert [item["readiness"] for item in before["repositories"]] == ["missing_index"]

    subprocess.run(
        [entrypoint, "repository", "sync", "--force-full"],
        cwd=repo,
        env=env,
        check=True,
        timeout=120,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    secret = "tools-installed-fixture-secret"
    ready_env = {**env, "MCP_CLIENT_SECRET": secret}
    session = "ready"
    async with open_effect_wire(install, tmp_path, ready_env) as wire:
        await negotiate(wire)
        listed = await wire.list_schemas(metadata)
        sessions[session] = wire.session
        assert tuple(tool["name"] for tool in listed) == CATALOG
        schemas = {tool["name"]: tool["outputSchema"] for tool in listed}
        for schema in schemas.values():
            Draft202012Validator.check_schema(schema)
        unknown = {**metadata, "name": "tools_installed_missing_name", "arguments": {}}
        denial = await wire.call("tools/call", unknown)
        assert denial["result"]["structuredContent"]["code"] == "handshake_required"
        assert denial["result"]["isError"] is True
        record = tool_frame(session, wire.sequence, denial, schemas["reindex"])
        record["denial_payload"] = record.pop("payload")
        record["frame_sha256"] = projection_digest(
            {key: value for key, value in record.items() if key != "frame_sha256"}
        )
        cases["tools.unknown_name.sync.handshake_required"] = record
        _, reindex_denial = await call(
            wire, "reindex", {}, expected_error=True, outcome="packaged_handshake_required"
        )
        assert reindex_denial == denial["result"]["structuredContent"]
        assert set(reindex_denial) == {"error", "code"}
        authorized, _ = await call(wire, "handshake", {"secret": secret}, outcome="authorized")
        assert authorized == {"authenticated": True}
        unknown_reply = await wire.call("tools/call", unknown)
        assert "result" not in unknown_reply
        assert unknown_reply["error"] == {
            "code": -32602,
            "message": "Unknown tool",
            "data": {"available_tools": list(CATALOG)},
        }
        cases["tools.unknown_name.sync.unknown"] = {
            **frame_link(session, wire.sequence, unknown_reply),
            "rpc_error_code": -32602,
        }
        wrong_method = await wire.call("tools/missing_method", metadata)
        assert wrong_method["error"]["code"] == -32601
        cases["tools.unknown_method.sync.unknown"] = {
            **frame_link(session, wire.sequence, wrong_method),
            "rpc_error_code": -32601,
        }
        assert secret not in json.dumps([denial, authorized, unknown_reply, wrong_method])
        calls = {
            "get_status": {},
            "search_code": {"query": TOKEN, "repository": str(repo)},
            "symbol_lookup": {"symbol": TOKEN, "repository": str(repo)},
            "list_plugins": {},
        }
        tool_flags = {}
        for name, arguments in calls.items():
            body, structured = await call(wire, name, arguments, outcome="ready")
            if name == "search_code":
                assert [(Path(row["file"]).name, row["line"]) for row in body] == [("smoke.py", 1)]
                assert structured == {"results": body}
            else:
                assert structured == body
                if name == "get_status":
                    assert [item["readiness"] for item in body["repositories"]] == ["ready"]
                if name == "symbol_lookup":
                    assert Path(body["defined_in"]).name == source.name
                if name == "list_plugins":
                    availability = body["plugin_availability"]
                    assert availability
                    counts = Counter(row["state"] for row in availability)
                    assert body["availability_counts"] == counts
                    cases["tools.list_plugins.sync.ready"]["availability_rows"] = len(availability)
            assert_single_match(schemas[name], structured)
            tool_flags[name] = False
        for name, arguments in (
            ("write_summaries", {"repository": str(repo)}),
            ("handshake", {"secret": "tools-fixture-no-config"}),
        ):
            body, structured = await call(
                wire, name, arguments, expected_error=True, outcome="refused"
            )
            assert body == structured
            assert_single_match(schemas[name], structured)
            tool_flags[name] = True
        for persisted in (False, True):
            _, sample = await call(
                wire,
                "summarize_sample",
                {"paths": [str(source)], "persist": persisted},
                expected_error=True,
                outcome="write_refused" if persisted else "read_refused",
            )
            assert_single_match(schemas["summarize_sample"], sample)
        tool_flags["summarize_sample"] = True

        def published_record():
            # Read via a new connection. Drop obsolete generation copies from
            # the candidates by asking which generation the registry publishes.
            registry = json.loads((tmp_path / "registry.json").read_text())
            [record] = registry.values()
            return record

        def published_database():
            return Path(published_record()["index_path"])

        def symbol_names():
            database = published_database()
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
                return {row[0] for row in reader.execute("SELECT name FROM symbols")}

        assert TOKEN in symbol_names()
        indexed_file, structured = await call(
            wire, "reindex", {"path": str(source)}, outcome="file"
        )
        assert indexed_file["mode"] == "file"
        assert_single_match(schemas["reindex"], structured)
        old_database = published_database()
        old_generation = published_record()["index_generation"]
        with closing(sqlite3.connect(old_database)) as seed:
            file_id, obsolete_chunk = seed.execute(
                "SELECT file_id, chunk_id FROM code_chunks ORDER BY chunk_index LIMIT 1"
            ).fetchone()
            seed.execute(
                "INSERT INTO chunk_summaries"
                "(chunk_hash,file_id,chunk_start,chunk_end,summary_text,prompt_fingerprint) "
                "VALUES (?,?,1,1,'Obsolete fixture summary.','old-fingerprint')",
                (obsolete_chunk, file_id),
            )
            seed.execute(
                "INSERT INTO semantic_points(profile_id,chunk_id,point_id,collection) "
                "VALUES ('tools-fixture',?,42,'tools-fixture')",
                (obsolete_chunk,),
            )
            seed.commit()

        def derived_rows(database):
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
                return (
                    reader.execute(
                        "SELECT prompt_fingerprint FROM chunk_summaries WHERE chunk_hash = ?",
                        (obsolete_chunk,),
                    ).fetchone(),
                    reader.execute(
                        "SELECT point_id FROM semantic_points WHERE chunk_id = ?",
                        (obsolete_chunk,),
                    ).fetchone(),
                )

        replacement = "tools_receipt_replaced"
        before_symbols = symbol_names()
        before_derived = derived_rows(old_database)
        assert before_derived == (("old-fingerprint",), (42,))
        assert TOKEN in before_symbols and replacement not in before_symbols
        source.write_text(SOURCE.replace(TOKEN, replacement))
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Smoke",
                "-c",
                "user.email=smoke@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qam",
                "Replace synthetic symbol",
            ],
            cwd=repo,
            env=env,
            check=True,
            timeout=15,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        updated, structured = await call(
            wire, "reindex", {"repository": str(repo)}, outcome="staged_full"
        )
        assert updated["mode"] == "staged_full" and updated["mutation_performed"]
        assert_single_match(schemas["reindex"], structured)
        published = symbol_names()
        assert replacement in published and TOKEN not in published
        new_database = published_database()
        new_generation = published_record()["index_generation"]
        after_derived = derived_rows(new_database)
        assert new_database != old_database
        assert new_generation != old_generation and after_derived == (None, None)
        cases["tools.reindex.sync.staged_full"].update(
            {
                "generation_replaced": True,
                "generation_before_sha256": projection_digest(old_generation),
                "generation_after_sha256": projection_digest(new_generation),
                "storage_before": {
                    "old_symbol_present": TOKEN in before_symbols,
                    "replacement_symbol_present": replacement in before_symbols,
                    "obsolete_summary_present": before_derived[0] == ("old-fingerprint",),
                    "semantic_mapping_present": before_derived[1] == (42,),
                },
                "storage_after": {
                    "old_symbol_present": TOKEN in published,
                    "replacement_symbol_present": replacement in published,
                    "obsolete_summary_present": after_derived[0] == ("old-fingerprint",),
                    "semantic_mapping_present": after_derived[1] == (42,),
                },
                "old_symbol_removed": TOKEN not in published,
                "new_symbol_present": replacement in published,
                "derived_rows_removed": True,
            }
        )
        tool_flags["reindex"] = False
    outcome = {
        "schema": "mcp_protocol_tools_installed.v3",
        "source_revision": install["source_revision"],
        "wheel_sha256": install["wheel_sha256"],
        "protocol": era,
        "evidence_kind": "packaged_stdio",
        "catalog": [tool["name"] for tool in listed],
        "tool_errors": tool_flags,
        "cold_state": before["repositories"][0]["readiness"],
        "unknown_name_code": unknown_reply["error"]["code"],
        "unknown_method_code": wrong_method["error"]["code"],
        "old_symbol_removed": TOKEN not in published,
        "new_symbol_present": replacement in published,
        "derived_rows_removed": True,
        "sessions": sessions,
        "cases": cases,
    }
    outcome["projection_sha256"] = projection_digest(outcome)
    evidence_root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
    publish(evidence_root / f"tools-installed-{era}.json", outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2024-11-05", "2025-03-26"])
async def test_legacy_serialization_preserves_lexical_list_and_status_object(
    tmp_path, monkeypatch, era
):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    repo, _ = build_temp_repo(
        tmp_path,
        "fixture",
        seed_files={"target.py": "def receipt_fixture_lookup():\n    return 42\n"},
    )
    with boot_test_server(tmp_path, [repo]) as backend:
        monkeypatch.setattr(stdio_runner, "_gate", None)
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        async with _connected(era, raw_stdio=True) as (wire, init):
            assert init["protocolVersion"] == era
            tools = (await wire.result("tools/list"))["tools"]
            assert tuple(tool["name"] for tool in tools) == CATALOG
            schemas = {tool["name"]: tool["outputSchema"] for tool in tools}
            for schema in schemas.values():
                Draft202012Validator.check_schema(schema)
            search = await wire.result(
                "tools/call",
                {
                    "name": "search_code",
                    "arguments": {"query": "receipt_fixture_lookup", "repository": str(repo)},
                },
            )
            hits = json.loads(search["content"][0]["text"])
            assert search["isError"] is False
            assert isinstance(hits, list)
            assert [Path(hit["file"]).name for hit in hits] == ["target.py"]
            assert hits[0]["line"] == 1
            status = await wire.result("tools/call", {"name": "get_status", "arguments": {}})
            body = json.loads(status["content"][0]["text"])
            assert status["isError"] is False
            assert body["version"] == init["serverInfo"]["version"]
            assert len(body["repositories"]) == 1
            assert body["repositories"][0]["readiness"] == "ready"
            # The locked SDK emits the extension field on both legacy revisions.
            assert search["structuredContent"] == {"results": hits}
            assert status["structuredContent"] == body
            assert_single_match(schemas["search_code"], search["structuredContent"])
            assert_single_match(schemas["get_status"], body)
            missing = "tools_receipt_nonexistent_symbol"
            misses = {}
            for name, parameter in (("symbol_lookup", "symbol"), ("search_code", "query")):
                result = await wire.result(
                    "tools/call",
                    {
                        "name": name,
                        "arguments": {parameter: missing, "repository": str(repo)},
                    },
                )
                payload = json.loads(result["content"][0]["text"])
                assert result["isError"] is False
                assert result["structuredContent"] == payload
                assert_single_match(schemas[name], payload)
                misses[name] = payload
            assert_ready_misses(misses["symbol_lookup"], misses["search_code"], missing)
            plugins = await wire.result("tools/call", {"name": "list_plugins", "arguments": {}})
            body = json.loads(plugins["content"][0]["text"])
            assert plugins["isError"] is False
            assert plugins["structuredContent"] == body
            assert_single_match(schemas["list_plugins"], body)
            assert body["plugin_availability"]
            assert body["availability_counts"] == Counter(
                row["state"] for row in body["plugin_availability"]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_source_catalog_and_sanitization(monkeypatch, era):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    service_calls = []
    cases = {}

    def service_failure(**kwargs):
        service_calls.append(kwargs["options"].query)
        raise RuntimeError("private-provider-error")

    monkeypatch.setattr(stdio_runner.tool_handlers, "execute_search_service", service_failure)
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
        if discovery:
            discovered = await wire.result("server/discover", metadata)
            assert era in discovered["supportedVersions"]
        else:
            assert init["protocolVersion"] == era
        tools = (await wire.result("tools/list", metadata))["tools"]
        assert tuple(tool["name"] for tool in tools) == CATALOG
        for tool in tools:
            Draft202012Validator.check_schema(tool["outputSchema"])
        schema = tools[1]["outputSchema"]

        async def call(arguments, variant):
            frame = await wire.request(
                "tools/call", {**metadata, "name": "search_code", "arguments": arguments}
            )
            _, request_id, response = wire.responses[-1]
            assert frame == response
            cases[f"tools.search_code.sync.{variant}"] = tool_frame(
                "source", request_id, frame, schema
            )
            return frame["result"]

        for variant, arguments, expected in [
            ("service_failure", {"query": "private-query"}, "Search failed"),
            (
                "invalid_friction_category",
                {"query": "fixture", "friction_categories": ["private-category"]},
                "Invalid friction categories",
            ),
            ("whitespace_query", {"query": "   "}, "Invalid query"),
            ("empty_query", {"query": ""}, "Missing parameter"),
            ("invalid_limit", {"query": "fixture", "limit": 0}, "Invalid search source filters"),
        ]:
            reply = await call(arguments, variant)
            assert reply["isError"] is True
            payload = json.loads(reply["content"][0]["text"])
            assert payload["error"] == expected
            assert payload["details"]
            assert "private-" not in json.dumps(reply)
            assert_single_match(schema, payload)
            if "structuredContent" in reply:
                assert reply["structuredContent"] == payload
        assert service_calls == ["private-query"]

        for code in ("semantic_not_ready", "semantic_search_failed"):
            monkeypatch.setattr(
                stdio_runner.tool_handlers,
                "execute_search_service",
                lambda **kwargs: SimpleNamespace(
                    results=[],
                    semantic_requested=True,
                    source_type=None,
                    friction_categories=[],
                    history_labels=[],
                    history_repos=[],
                    include_source_metadata=False,
                    readiness=None,
                    semantic_readiness=None,
                    index_unavailable=None,
                    code=code,
                    semantic_profile_id="fixture",
                    semantic_collection_name="fixture",
                    message="Semantic results unavailable",
                ),
            )
            reply = await call({"query": "fixture", "semantic": True}, code)
            assert reply["isError"] is True
            payload = json.loads(reply["content"][0]["text"])
            assert payload["code"] == code
            assert payload["results"] == []
            assert_single_match(schema, payload)
            alternate_status = (
                "failed_runtime" if code == "semantic_not_ready" else "refused_not_ready"
            )
            contradictory_field = "details" if code == "semantic_not_ready" else "remediation"
            for malformed in (
                {**payload, "results": [{"file": "fixture.py"}]},
                {
                    "error": "Missing parameter",
                    "details": "'query' parameter is required",
                    "code": code,
                    "results": [{"file": "fixture.py"}],
                },
                {**payload, "semantic_fallback_status": alternate_status},
                {**payload, contradictory_field: "fixture"},
                {"results": [], "code": code},
                {**payload, "unexpected": True},
                {},
            ):
                assert not Draft202012Validator(schema).is_valid(malformed)
        assert_single_match(schema, {"results": [{"file": "fixture.py"}]})
        assert_single_match(schema, {"results": [{"file": "fixture.py"}], "code": "ok"})
        for status in ("refused_not_ready", "failed_runtime"):
            assert not Draft202012Validator(schema).is_valid(
                {
                    "results": [{"file": "fixture.py"}],
                    "semantic_requested": True,
                    "semantic_source": "semantic",
                    "semantic_fallback_status": status,
                }
            )
    evidence = {
        "schema": "mcp_protocol_tools_search_refusals.v1",
        "protocol": era,
        "fixture": "sdk_stdio_search_service",
        "evidence_kind": "injected_handler",
        "output_schema": schema,
        "cases": cases,
        "service_failures_entered": len(service_calls),
    }
    evidence["projection_sha256"] = projection_digest(evidence)
    verify_tools_search_refusals(evidence, era)
    if tools_matrix_invocation():
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        publish(root / f"tools-search-refusals-{era}.json", evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_shared_dispatch_outcomes_match_listed_schemas(monkeypatch, era):
    secret = "private-handshake-secret"
    wrong_secret = "private-wrong-secret"
    monkeypatch.setenv("MCP_CLIENT_SECRET", secret)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    cases = {}

    async def observe(wire, tool, arguments, error, variant, session="source"):
        frame = await wire.request(
            "tools/call", {**metadata, "name": tool["name"], "arguments": arguments}
        )
        _, request_id, response = wire.responses[-1]
        assert frame == response
        reply = frame["result"]
        assert reply["isError"] is bool(error)
        payload = json.loads(reply["content"][0]["text"])
        assert payload.get("error") == error
        assert reply["structuredContent"] == payload
        assert "private-" not in json.dumps(reply)
        assert_single_match(tool["outputSchema"], payload)
        cases[f"tools.{tool['name']}.sync.{variant}"] = tool_frame(
            session, request_id, frame, tool["outputSchema"]
        )
        return payload

    async def observe_text(wire, name, arguments, variant, expected, *, task=False):
        task_params = {"task": {"ttl": 5000}} if task else {}
        frame = await wire.request(
            "tools/call", {**metadata, "name": name, "arguments": arguments, **task_params}
        )
        _, request_id, response = wire.responses[-1]
        assert frame == response
        result = frame["result"]
        assert result["isError"] is True
        assert result["content"] == [{"type": "text", "text": expected}]
        assert "structuredContent" not in result
        assert result.get("resultType") == ("complete" if discovery else None)
        cases[f"tools.{name}.sync.{variant}"] = {
            **frame_link("source", request_id, frame),
            "is_error": True,
            "structured_present": False,
            "text": expected,
        }

    handler_calls = []

    async def fail(**kwargs):
        handler_calls.append("exception")
        raise RuntimeError("private-dispatch-error")

    async def empty(**kwargs):
        handler_calls.append("empty")
        return []

    async with _connected(None if discovery else era, raw_stdio=True) as (wire, _):
        if discovery:
            await wire.result("server/discover", metadata)
        tools = (await wire.result("tools/list", metadata))["tools"]
        assert tuple(tool["name"] for tool in tools) == CATALOG
        protected = tools[:-1]
        arguments = {"symbol_lookup": {"symbol": "fixture"}, "search_code": {"query": "fixture"}}
        for tool in protected:
            payload = await observe(
                wire,
                tool,
                {},
                "Authentication required: call the 'handshake' tool with the correct secret first.",
                "handshake_required",
            )
            assert payload["code"] == "handshake_required"
            if tool["name"] == "reindex":
                schema = tool["outputSchema"]
                verify_tools_output_schema(
                    schema,
                    payload,
                    malformed=tuple(
                        {**payload, field: value}
                        for field, value in (
                            ("cause", "repository_owner_changed"),
                            ("cause", "partial_index_failure"),
                            ("hint", "Check the current repository status before retrying."),
                            ("mutation_performed", True),
                            ("indexed_files", 1),
                            ("durable_files", 1),
                            ("summaries_written", 1),
                            ("generation_published", False),
                            ("registry_failure_recorded", False),
                            ("failed_database_retained", True),
                            ("failed_history_recorded", False),
                        )
                    ),
                )
                assert_single_match(
                    schema,
                    {
                        **payload,
                        "mutation_performed": False,
                        "indexed_files": 0,
                        "durable_files": 0,
                    },
                )
        handshake = tools[-1]
        assert (
            await observe(
                wire, handshake, {"secret": wrong_secret}, "Invalid secret.", "wrong_secret"
            )
        ) == {
            "error": "Invalid secret.",
            "code": "handshake_required",
        }
        await observe_text(
            wire,
            "handshake",
            {},
            "missing_argument",
            "Input validation error: 'secret' is a required property",
        )
        await observe_text(
            wire,
            "handshake",
            {"secret": [wrong_secret]},
            "invalid_argument",
            "Input validation error: secret failed the type rule",
        )
        assert (await observe(wire, handshake, {"secret": secret}, None, "authorized")) == {
            "authenticated": True
        }
        for name, field in (("symbol_lookup", "symbol"), ("search_code", "query")):
            await observe_text(
                wire,
                name,
                {},
                "missing_argument",
                f"Input validation error: {field!r} is a required property",
            )
        for name, field in (
            ("symbol_lookup", "symbol"),
            ("search_code", "query"),
            ("reindex", "path"),
            ("write_summaries", "repository"),
            ("summarize_sample", "paths"),
        ):
            await observe_text(
                wire,
                name,
                {**arguments.get(name, {}), field: {"private-invalid": True}},
                "invalid_argument",
                f"Input validation error: {field} failed the type rule",
            )
        for name in ("get_status", "list_plugins"):
            await observe_text(
                wire,
                name,
                {"private-invalid": True},
                "invalid_argument",
                "Input validation error: arguments failed the additionalProperties rule",
            )
        await observe_text(
            wire,
            "search_code",
            {"query": "fixture", "source_type": "private-source"},
            "invalid_source_type",
            "Input validation error: source_type failed the enum rule",
        )
        if not discovery:
            for name in (
                "symbol_lookup",
                "search_code",
                "get_status",
                "list_plugins",
                "summarize_sample",
            ):
                frame = await wire.request(
                    "tools/call",
                    {
                        "name": name,
                        "arguments": arguments.get(name, {}),
                        "task": {"ttl": 5000},
                    },
                )
                assert frame["error"] == {
                    "code": -32601,
                    "message": "This tool does not support task-augmented invocation",
                }
                cases[f"tools.{name}.sync.forbidden_task"] = {
                    **frame_link("source", wire.responses[-1][1], frame),
                    "is_error": None,
                    "structured_present": False,
                }
        monkeypatch.setattr(stdio_runner, "initialization_error", "private-init-error")
        for tool in protected:
            await observe(
                wire,
                tool,
                arguments.get(tool["name"], {}),
                "MCP server initialization failed",
                "initialization_error",
            )
        monkeypatch.setattr(stdio_runner, "initialization_error", None)
        for tool in protected:
            name = tool["name"]
            handler = f"handle_{name}"
            with monkeypatch.context() as injection:
                injection.setattr(stdio_runner.tool_handlers, handler, fail)
                await observe(
                    wire,
                    tool,
                    arguments.get(name, {}),
                    f"Tool execution failed: {name}",
                    "dispatch_error",
                )
                injection.setattr(stdio_runner.tool_handlers, handler, empty)
                await observe(
                    wire, tool, arguments.get(name, {}), "No response generated", "empty_response"
                )
                assert handler_calls == ["exception", "empty"]
                handler_calls.clear()
        availability_calls = []

        def unavailable_plugins():
            availability_calls.append(True)
            raise RuntimeError("private-plugin-availability-error")

        with monkeypatch.context() as injection:
            injection.setattr(PluginFactory, "get_plugin_availability", unavailable_plugins)
            plugin_tool = next(tool for tool in protected if tool["name"] == "list_plugins")
            await observe(
                wire, plugin_tool, {}, "Tool execution failed: list_plugins", "availability_failure"
            )
        assert availability_calls == [True]

        async def fail_after_validation(name, *args, **kwargs):
            handler_calls.append(name)
            raise RuntimeError("private-sdk-boundary")

        with monkeypatch.context() as injection:
            injection.setattr(stdio_runner, "call_tool", fail_after_validation)
            for tool in tools:
                name = tool["name"]
                valid = {"secret": secret} if name == "handshake" else arguments.get(name, {})
                await observe_text(wire, name, valid, "sdk_dispatch_error", "Tool execution failed")
        assert handler_calls == list(CATALOG)

    monkeypatch.delenv("MCP_CLIENT_SECRET")
    monkeypatch.setattr(stdio_runner, "_gate", None)
    async with _connected(None if discovery else era, raw_stdio=True) as (wire, _):
        if discovery:
            await wire.result("server/discover", metadata)
        assert (
            await observe(
                wire,
                handshake,
                {"secret": secret},
                "Invalid secret.",
                "unconfigured",
                "unconfigured",
            )
        ) == {
            "error": "Invalid secret.",
            "code": "handshake_required",
        }
    evidence = {
        "schema": "mcp_protocol_tools_shared_dispatch.v3",
        "fixture": "sdk_stdio_common_producers",
        "protocol": era,
        "evidence_kind": "injected_handler",
        "tools": [tool["name"] for tool in tools],
        "schemas": {tool["name"]: tool["outputSchema"] for tool in tools},
        "cases": cases,
    }
    evidence["projection_sha256"] = projection_digest(evidence)
    verify_tools_shared_dispatch_witness(evidence, era)
    if tools_matrix_invocation():
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        publish(root / f"tools-shared-dispatch-{era}.json", evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_search_timeout_sanitizes_after_service_entry(monkeypatch, era):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    wait_for = asyncio.wait_for

    def blocked_search(**kwargs):
        entered.set()
        try:
            release.wait(timeout=5)
        finally:
            finished.set()

    async def short_search_deadline(future, timeout):
        if timeout != 10.0:
            return await wait_for(future, timeout)
        assert await asyncio.to_thread(entered.wait, 2)
        return await wait_for(future, 0.01)

    monkeypatch.setattr(stdio_runner.tool_handlers, "execute_search_service", blocked_search)
    monkeypatch.setattr(stdio_runner.tool_handlers.asyncio, "wait_for", short_search_deadline)
    discovery = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if discovery else {}
    try:
        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            tools = (await wire.result("tools/list", metadata))["tools"]
            frame = await wire.request(
                "tools/call",
                {**metadata, "name": "search_code", "arguments": {"query": "private-query"}},
            )
            _, request_id, response = wire.responses[-1]
            assert frame == response
            reply = frame["result"]
            payload = json.loads(reply["content"][0]["text"])
            assert payload["error"] == "Search timeout"
            assert reply["isError"] is True
            assert reply["structuredContent"] == payload
            assert "private-query" not in json.dumps(reply)
            schema = tools[1]["outputSchema"]
            case = tool_frame("source", request_id, frame, schema)
    finally:
        release.set()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 2)
    assert entered.is_set() and finished.is_set()
    if tools_matrix_invocation():
        evidence = {
            "schema": "mcp_protocol_tools_nested_failure.v1",
            "protocol": era,
            "fixture": "sdk_stdio_search_timeout",
            "evidence_kind": "injected_handler",
            "output_schema": schema,
            "case": case,
            "entry_counts": {"service": 1, "settled": 1},
        }
        evidence["projection_sha256"] = projection_digest(evidence)
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        publish(root / f"tools-search-timeout-{era}.json", evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_sample_sanitizes_an_individual_failure_in_a_mixed_result(tmp_path, monkeypatch, era):
    monkeypatch.delenv("MCP_CLIENT_SECRET", raising=False)
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(stdio_runner, "dispatcher", object())
    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            _get_model_name=lambda: "fixture",
            update_session=lambda session: None,
        ),
    )
    store = SQLiteStore(tmp_path / "index.db")
    monkeypatch.setattr(stdio_runner, "sqlite_store", store)
    calls = []
    read_failures = {
        "missing.py": FileNotFoundError,
        "directory.py": IsADirectoryError,
        "denied.py": PermissionError,
    }
    attempted_reads = []

    def open_file(path, *args, **kwargs):
        name = Path(path).name
        if name in read_failures:
            attempted_reads.append(name)
            raise read_failures[name]("private-file-read-error")
        return open(path, *args, **kwargs)

    async def summarize(self, *, file_path, **kwargs):
        name = Path(file_path).name
        calls.append(name)
        if name == "failing.py":
            raise RuntimeError("private-provider-error /private/provider-path private-secret")
        return SimpleNamespace(
            summaries=[],
            summaries_written=0,
            chunks_attempted=0,
            authoritative_chunks=0,
            missing_chunk_ids=[],
            remaining_chunks=0,
            scope_drained=True,
            blocked_call_reason=None,
        )

    monkeypatch.setattr(FileBatchSummarizer, "summarize_file_chunks", summarize)
    monkeypatch.setattr(stdio_runner.tool_handlers, "open", open_file, raising=False)
    try:
        repo_id = store.ensure_repository_row(tmp_path)
        paths = [tmp_path / name for name in ("failing.py", "working.py", *read_failures)]
        for path in paths:
            path.write_text("pass\n", encoding="utf-8")
            store.store_file(repo_id, path=path, relative_path=path.name, language="python")
        discovery = era == "2026-07-28"
        metadata = {"_meta": MODERN_META} if discovery else {}
        async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
            if discovery:
                assert era in (await wire.result("server/discover", metadata))["supportedVersions"]
            else:
                assert init["protocolVersion"] == era
            tools = (await wire.result("tools/list", metadata))["tools"]
            arguments = {"paths": [str(path) for path in paths]}
            frame = await wire.request(
                "tools/call",
                {**metadata, "name": "summarize_sample", "arguments": arguments},
            )
            _, request_id, response = wire.responses[-1]
            assert frame == response
            result = frame["result"]
            payload = json.loads(result["content"][0]["text"])
            rows = {Path(row["file_path"]).name: row for row in payload["files"]}
            assert sorted(calls) == ["failing.py", "working.py"]
            assert set(attempted_reads) == set(read_failures) and len(attempted_reads) == len(
                read_failures
            )
            assert rows["failing.py"]["error"] == "Could not summarize file"
            assert rows["working.py"]["summaries"] == []
            assert all(rows[name]["error"] == "Could not read file" for name in read_failures)
            assert result["isError"] is False
            assert payload == result["structuredContent"]
            for marker in (
                "private-provider-error",
                "/private/provider-path",
                "private-secret",
                "private-file-read-error",
            ):
                assert marker not in json.dumps(result)
            schema = tools[6]["outputSchema"]
            assert_single_match(schema, payload)
            malformed = {
                **payload,
                "files": [{**rows["working.py"], "error": "Could not summarize file"}],
            }
            assert not Draft202012Validator(schema).is_valid(malformed)
            for field, value in (
                ("persisted", True),
                ("mutation_performed", True),
                ("cancelled", True),
                ("generation_published", False),
                ("cause", "partial_index_failure"),
                ("cause", "fixture"),
            ):
                altered = {**payload, field: value}
                altered_result = {
                    **result,
                    "structuredContent": altered,
                    "content": [{"type": "text", "text": json.dumps(altered)}],
                }
                with pytest.raises(ReceiptError, match="tools_mixed_sample_"):
                    tool_frame(
                        "source",
                        request_id,
                        {**frame, "result": altered_result},
                        schema,
                        mixed_sample_arguments=arguments,
                    )
            case = tool_frame("source", request_id, frame, schema, mixed_sample_arguments=arguments)
    finally:
        store.close()
    if tools_matrix_invocation():
        evidence = {
            "schema": "mcp_protocol_tools_nested_failure.v1",
            "protocol": era,
            "fixture": "sdk_stdio_sample_mixed",
            "evidence_kind": "injected_handler",
            "output_schema": schema,
            "case": case,
            "entry_counts": {"batch": len(calls), "read_failures": len(attempted_reads)},
        }
        evidence["projection_sha256"] = projection_digest(evidence)
        root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
        publish(root / f"tools-sample-mixed-{era}.json", evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "persist", "batch_fails", "overwrites"),
    [
        ("summarize_sample", False, False, False),
        ("summarize_sample", True, False, True),
        ("summarize_sample", False, True, False),
        ("write_summaries", True, False, True),
        ("search_code", False, False, False),
    ],
    ids=[
        "batch-read-only",
        "batch-overwrite",
        "fallback-overwrite",
        "explicit-overwrite",
        "queued-search-unchanged",
    ],
)
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_injected_summary_overwrite_witness(
    tmp_path,
    monkeypatch,
    caplog,
    name,
    persist,
    batch_fails,
    overwrites,
    era,
):
    """Exercise real fallback and persistence with deterministic provider responses."""
    secret = "fixture-writer-secret"
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setenv("MCP_CLIENT_SECRET", secret)
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "standalone_local")
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    for key in ("CEREBRAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(stdio_runner, "_gate", None)
    monkeypatch.setattr(
        stdio_runner,
        "_lazy_summarizer",
        SimpleNamespace(
            can_summarize=lambda: True,
            _get_model_name=lambda: "tools-fixture-model",
            update_session=lambda session: None,
        ),
    )
    monkeypatch.setattr(
        Settings,
        "get_profile_summarization_config",
        lambda self, profile: {
            "base_url": "http://127.0.0.1:1/v1",
            "model_name": "tools-fixture-model",
        },
    )
    monkeypatch.setattr(
        ChunkWriter,
        "_resolve_effective_profile_model",
        lambda self, **kwargs: None,
    )
    provider_calls = []
    sentinel = "private-fixture-provider-error"
    summary = "Synthetic updated summary."

    async def provider(self, system, prompt, **kwargs):
        if "Summarize each chunk" in prompt:
            provider_calls.append("batch")
            if batch_fails:
                raise RuntimeError(sentinel)
            return (
                json.dumps({"summaries": [{"chunk_id": chunk_id, "summary": summary}]}),
                "fixture",
            )
        provider_calls.append("per_chunk")
        return summary, "fixture"

    from mcp_server.indexing.summarization import _dispatch_provider

    monkeypatch.setattr(
        ChunkWriter,
        "_call_profile_api",
        lambda self, *args, **kwargs: _dispatch_provider(provider, self, *args, **kwargs),
    )
    repo, _ = build_temp_repo(tmp_path, "fixture", seed_files={"sample.py": "value = 42\n"})
    source = repo / "sample.py"
    chunk_id = "tools-receipt-sample"
    with boot_test_server(tmp_path, [repo]) as backend:
        monkeypatch.setattr(stdio_runner, "dispatcher", backend.dispatcher)
        monkeypatch.setattr(stdio_runner, "_repo_resolver", backend.repo_resolver)
        context = backend.repo_resolver.resolve(repo)
        store = context.sqlite_store
        with closing(sqlite3.connect(store.db_path)) as connection:
            file_id = connection.execute(
                "SELECT id FROM files WHERE relative_path = 'sample.py'"
            ).fetchone()[0]
            connection.execute("DELETE FROM code_chunks WHERE file_id = ?", (file_id,))
            connection.commit()
        store.store_chunk(
            file_id=file_id,
            content="value = 42\n",
            content_start=0,
            content_end=11,
            line_start=1,
            line_end=1,
            chunk_id=chunk_id,
            node_id="fixture-node",
            treesitter_file_id="fixture-file",
            language="python",
            node_type="assignment",
        )
        store.store_chunk_summary(
            chunk_hash=chunk_id,
            file_id=file_id,
            chunk_start=1,
            chunk_end=1,
            summary_text="Synthetic obsolete summary.",
            llm_model="old-model",
            is_authoritative=name != "search_code",
            profile_id="tools-fixture",
            prompt_fingerprint="old-fingerprint",
        )
        with closing(sqlite3.connect(store.db_path)) as connection:
            connection.execute(
                "INSERT INTO semantic_points(profile_id, chunk_id, point_id, collection) "
                "VALUES ('tools-fixture', ?, 42, 'tools-fixture')",
                (chunk_id,),
            )
            connection.commit()

        def snapshot():
            with closing(
                sqlite3.connect(Path(store.db_path).as_uri() + "?mode=ro", uri=True)
            ) as reader:
                [row] = reader.execute(
                    "SELECT summary_text, prompt_fingerprint FROM chunk_summaries WHERE chunk_hash = ?",
                    (chunk_id,),
                ).fetchall()
                mappings = reader.execute(
                    "SELECT point_id FROM semantic_points WHERE chunk_id = ?",
                    (chunk_id,),
                ).fetchall()
                assert len(mappings) <= 1
                return row, mappings[0] if mappings else None

        before, mapping_before = snapshot()
        assert before == ("Synthetic obsolete summary.", "old-fingerprint")
        writes = []
        store_summary = SQLiteStore.store_chunk_summary

        def record_write(self: SQLiteStore, chunk_hash: str, *args: Any, **kwargs: Any) -> bool:
            writes.append(chunk_hash)
            return store_summary(self, chunk_hash, *args, **kwargs)

        monkeypatch.setattr(SQLiteStore, "store_chunk_summary", record_write)
        arguments = {
            "summarize_sample": {"paths": [str(source)], "persist": persist},
            "write_summaries": {"repository": str(repo), "limit": 1},
            "search_code": {"repository": str(repo), "query": "value"},
        }[name]
        expected_calls = ["batch", "per_chunk"] if batch_fails else ["batch"]
        writer = None
        enqueued = []
        settled = []
        if name == "search_code":
            expected_calls = []
            assert store.find_chunk_at_line(str(source), 1)["chunk_hash"] == chunk_id
            writer = LazyChunkWriter(
                store.db_path,
                None,
                summarization_config={
                    "base_url": "http://127.0.0.1:1/v1",
                    "model_name": "tools-fixture-model",
                    "profile_id": "tools-fixture",
                },
            )
            monkeypatch.setattr(stdio_runner, "sqlite_store", store)
            monkeypatch.setattr(stdio_runner, "_lazy_summarizer", writer)
            enqueue = writer.enqueue
            summarize_queued = writer._summarize_queued

            def record_enqueue(chunk, *, write_fence=None):
                assert "metadata" in chunk
                enqueued.append(chunk["chunk_hash"])
                enqueue(chunk, write_fence=write_fence)

            async def record_settlement(item: Any) -> str | None:
                result = await summarize_queued(item)
                settled.append(
                    {
                        "chunk_id": item.chunk["chunk_hash"],
                        "metadata_present": "metadata" in item.chunk,
                        "returned_summary": result is not None,
                    }
                )
                return result

            monkeypatch.setattr(writer, "enqueue", record_enqueue)
            monkeypatch.setattr(writer, "_summarize_queued", record_settlement)
            writer.start()
        zero_work_cases = {}
        try:
            discovery = era == "2026-07-28"
            metadata = {"_meta": MODERN_META} if discovery else {}
            async with _connected(None if discovery else era, raw_stdio=True) as (wire, init):
                if discovery:
                    assert (
                        era in (await wire.result("server/discover", metadata))["supportedVersions"]
                    )
                else:
                    assert init["protocolVersion"] == era
                listed = (await wire.result("tools/list", metadata))["tools"]
                params = {**metadata, "name": name, "arguments": arguments}
                denial = await wire.result("tools/call", params)
                assert denial["isError"] is True
                assert denial["structuredContent"]["code"] == "handshake_required"
                authorized = await wire.result(
                    "tools/call",
                    {
                        **metadata,
                        "name": "handshake",
                        "arguments": {"secret": secret},
                    },
                )
                assert authorized["structuredContent"] == {"authenticated": True}
                reply = await wire.request("tools/call", params)
                request_id = wire.responses[-1][1]
                result = reply["result"]
                if name == "write_summaries":
                    unchanged = snapshot()
                    calls_before = len(provider_calls)
                    empty = await wire.request("tools/call", params)
                    schema = next(item["outputSchema"] for item in listed if item["name"] == name)
                    zero_work_cases["tools.write_summaries.sync.zero_work"] = {
                        **tool_frame("source", wire.responses[-1][1], empty, schema),
                        "storage_unchanged": snapshot() == unchanged,
                        "provider_requests": len(provider_calls) - calls_before,
                    }
                if writer is not None:
                    assert enqueued == [chunk_id]
                    await asyncio.wait_for(writer.queue.join(), 5)
                    assert settled == [
                        {
                            "chunk_id": chunk_id,
                            "metadata_present": True,
                            "returned_summary": False,
                        }
                    ]
                    assert writer.work.fallback_reasons == {"search_warmup_disabled": 1}
                    assert not any(
                        "Error summarizing chunk" in message for message in caplog.messages
                    )
        finally:
            if writer is not None:
                await writer.stop()
        assert provider_calls == expected_calls, result.get("structuredContent")
        assert result["isError"] is False and sentinel not in json.dumps(result)
        body = result["structuredContent"]
        if name == "summarize_sample":
            assert body["persisted"] is persist
            assert body["files"][0]["summaries"][0]["summary"] == summary
        elif name == "write_summaries":
            assert body["persisted"] is True and body["chunks_summarized"] == 1
        else:
            assert [Path(row["file"]).name for row in body["results"]] == [source.name]
        tool = next(item for item in listed if item["name"] == name)
        assert_single_match(tool["outputSchema"], body)
        if name == "write_summaries":
            registry = MCPTaskRegistry()
            for cancelled in (False, True):
                state = await registry.create_task(TaskMetadata())
                task = _FakeTask(state.task_id)
                if cancelled:
                    task.request_cancellation()
                calls_before = len(provider_calls)
                task_output = await run_write_summaries_task(
                    task=task,
                    registry=registry,
                    active_store=store,
                    current_session=None,
                    client_name=None,
                    limit_arg=1,
                    model_used="tools-fixture-model",
                )
                task_body = task_output.structured_content
                variant = "cancelled" if cancelled else "zero_work"
                zero_work_cases[f"tools.write_summaries.task_result.{variant}"] = {
                    "payload": project_payload(tool["outputSchema"], task_body),
                    "text_matches": json.loads(task_output.content[0].text) == task_body,
                    "is_error": task_output.is_error,
                    "storage_unchanged": snapshot() == unchanged,
                    "provider_requests": len(provider_calls) - calls_before,
                }
            assert provider_calls == expected_calls
            malformed = ({}, {**body, "chunks_summarized": "one"})
            verify_tools_output_schema(tool["outputSchema"], body, malformed=malformed)
            modified = deepcopy(tool)
            modified["outputSchema"] = {"type": "object"}
            with pytest.raises(ReceiptError, match="^tools_blanket_schema$"):
                verify_tools_output_schema(modified["outputSchema"], body, malformed=malformed)
        after, mapping_after = snapshot()
        assert writes == ([chunk_id] if overwrites else [])
        assert mapping_before == (42,)
        if overwrites:
            assert (
                before != after
                and after[0] == summary
                and after[1]
                and after[1] != "old-fingerprint"
            )
            assert mapping_after is None
        else:
            assert after == before and mapping_after == mapping_before

    variant = {
        ("summarize_sample", False, False): "batch_read_only",
        ("summarize_sample", True, False): "overwrite",
        ("summarize_sample", False, True): "fallback_overwrite",
        ("write_summaries", True, False): "overwrite",
        ("search_code", False, False): "queued_unchanged",
    }[(name, persist, batch_fails)]
    outcome = {
        "schema": "mcp_protocol_tools_injected_effect.v2",
        "case_id": f"tools.{name}.sync.{variant}",
        "protocol": era,
        "fixture": "resolved_sqlite_writer",
        "evidence_kind": "injected_handler",
        "injections": ["provider", "runner_dependencies"],
        "provider_requests": dict(Counter(provider_calls)),
        "enqueued": len(enqueued),
        "queue_drained": writer is not None and writer.queue.empty(),
        "queue_settlements": settled,
        "queue_work": writer.work.to_dict() if writer is not None else None,
        "summary_write_attempts": len(writes),
        "summary_overwritten": before != after,
        "semantic_mapping_removed": mapping_before is not None and mapping_after is None,
        "persist_argument": persist,
        **tool_frame(
            "source",
            request_id,
            reply,
            tool["outputSchema"],
            mixed_sample_arguments=arguments if name == "summarize_sample" and persist else None,
        ),
        "output_schema": tool["outputSchema"],
        "storage_before": {
            "obsolete_summary": before[0] == "Synthetic obsolete summary.",
            "updated_summary": before[0] == summary,
            "old_fingerprint": before[1] == "old-fingerprint",
            "mapping_present": mapping_before is not None,
            "point_id": mapping_before[0],
        },
        "storage_after": {
            "obsolete_summary": after[0] == "Synthetic obsolete summary.",
            "updated_summary": after[0] == summary,
            "old_fingerprint": after[1] == "old-fingerprint",
            "mapping_present": mapping_after is not None,
            "point_id": mapping_after[0] if mapping_after is not None else None,
        },
    }
    if name == "write_summaries":
        outcome["zero_work_cases"] = zero_work_cases
    outcome["projection_sha256"] = projection_digest(outcome)
    _check_injected_effect_controls(
        tmp_path,
        outcome,
        name,
        variant,
        era,
        tool["outputSchema"],
        denial["structuredContent"],
    )
    if tools_matrix_invocation():
        publish(
            Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
            / f"tools-injected-{era}-{name}-{variant}.json",
            outcome,
        )


def _check_injected_effect_controls(
    tmp_path: Path,
    outcome: dict,
    name: str,
    variant: str,
    era: str,
    schema: dict,
    denial: dict,
) -> None:
    """Challenge the matrix reader with independently resealed private copies."""
    filename = f"tools-injected-{era}-{name}-{variant}.json"
    frame_fields = (
        "session",
        "request_id",
        "response_id",
        "result_present",
        "rpc_error_code",
        "structured_present",
        "is_error",
        "payload",
        "code",
        "text_matches",
    )
    sync_id = "tools.write_summaries.sync.zero_work"

    def frame_digest(frame: dict) -> str:
        return projection_digest({key: frame[key] for key in frame_fields if key in frame})

    def write_copy(label: str, observation: dict, *, bad_nested_digest: bool = False) -> Path:
        root = tmp_path.resolve() / label
        root.mkdir(mode=0o700)
        copy = {key: value for key, value in observation.items() if key != "projection_sha256"}
        if "zero_work_cases" in copy:
            cases = copy["zero_work_cases"]
            sync = cases[sync_id]
            nested_digest = "0" * 64 if bad_nested_digest else frame_digest(sync)
            copy["zero_work_cases"] = {**cases, sync_id: {**sync, "frame_sha256": nested_digest}}
        copy["frame_sha256"] = frame_digest(copy)
        copy["projection_sha256"] = projection_digest(copy)
        publish(root / filename, copy)
        return root

    def read_current(root: Path) -> dict:
        return read_tools_injected_effect(root, name, variant, era, schema)

    def reject(
        label: str, reason: str, *, bad_nested_digest: bool = False, **changes: object
    ) -> None:
        root = write_copy(label, {**outcome, **changes}, bad_nested_digest=bad_nested_digest)
        with pytest.raises(ReceiptError, match=f"^{reason}$"):
            read_current(root)

    original = write_copy("positive", outcome)
    checked = read_current(original)
    assert checked == outcome
    row = tools_case_projection(
        f"tools.{name}.sync.{variant}",
        checked,
        checked,
        schema,
        omit_legacy_injected_rpc=True,
    )
    assert (
        row["schema_branch"]
        == {"summarize_sample": 9, "write_summaries": 8, "search_code": 6}[name]
    )
    reject("denial", "tools_injected_success", payload=project_payload(schema, denial))
    reject("schema", "tools_listed_schema_identity", output_schema={"oneOf": [{"type": "object"}]})
    reject("downgrade", "tools_injected_identity", schema="mcp_protocol_tools_injected_effect.v1")
    reject("wrong-case", "tools_injected_identity", case_id="tools.search_code.sync.other")
    reject(
        "persist-argument",
        "tools_injected_storage",
        persist_argument=not outcome["persist_argument"],
    )
    reject(
        "writes",
        "tools_injected_writes",
        summary_write_attempts=1 - outcome["summary_write_attempts"],
    )
    reject(
        "write-type",
        "tools_injected_writes",
        summary_write_attempts=bool(outcome["summary_write_attempts"]),
    )
    reject("provider", "tools_injected_storage", provider_requests={"batch": 2})
    reject(
        "overwrite",
        "tools_injected_storage",
        summary_overwritten=not outcome["summary_overwritten"],
    )
    reject(
        "mapping",
        "tools_injected_storage",
        semantic_mapping_removed=not outcome["semantic_mapping_removed"],
    )
    after = outcome["storage_after"]
    for key in ("obsolete_summary", "updated_summary", "old_fingerprint", "mapping_present"):
        reject(key, "tools_injected_storage", storage_after={**after, key: not after[key]})
    reject("point", "tools_injected_storage", storage_after={**after, "point_id": 43})

    payload = outcome["payload"]
    if name == "search_code":
        reject("no-enqueue", "tools_injected_storage", enqueued=0)
        reject("no-drain", "tools_injected_storage", queue_drained=False)
        reject("provider-once", "tools_injected_storage", provider_requests={"per_chunk": 1})
        reject("no-settlement", "tools_injected_queue", queue_settlements=[])
        entry = outcome["queue_settlements"][0]
        for key, value in (
            ("chunk_id", "other"),
            ("metadata_present", False),
            ("returned_summary", True),
        ):
            reject(key, "tools_injected_queue", queue_settlements=[{**entry, key: value}])
        reject(
            "no-warmup",
            "tools_injected_queue",
            queue_work={**outcome["queue_work"], "fallback_reasons": {}},
        )
    else:
        reject(
            "persisted",
            "tools_injected_success",
            payload={**payload, "persisted": not payload["persisted"]},
        )
    if name == "write_summaries":
        reject("provider-type", "tools_injected_storage", provider_requests={"batch": True})
        reject(
            "cancelled-overwrite",
            "tools_injected_write_payload",
            payload={
                **payload,
                "summary_chunks_attempted": 0,
                "summary_missing_chunks": 1,
                "cancelled": True,
            },
        )
        for key, value in (
            ("summary_chunks_attempted", 0),
            ("summary_missing_chunks", 1),
            ("cancelled", True),
            ("limit", 2),
            ("model_used", None),
        ):
            reject(key, "tools_injected_write_payload", payload={**payload, key: value})
        for key in ("summary_chunks_attempted", "summary_missing_chunks", "limit"):
            reject(
                f"{key}-type",
                "tools_injected_write_payload",
                payload={**payload, key: float(payload[key])},
            )
        reject(
            "summarized-type",
            "tools_injected_success",
            payload={**payload, "chunks_summarized": 1.0},
        )

        def work_changes(body: dict) -> dict:
            work = body["summary_work"]
            return {
                **{
                    key: {**work, key: value + 1}
                    for key, value in work.items()
                    if type(value) is int
                },
                "fallback": {**work, "fallback_reasons": {"batch_failure": 1}},
                "committed": {**work, "summaries_committed": 1},
                "type": {**work, "generation_calls": float(work["generation_calls"])},
            }

        for label, work in work_changes(payload).items():
            reject(
                f"work-{label}", "tools_injected_work", payload={**payload, "summary_work": work}
            )
        reject(
            "no-work",
            "tools_injected_work",
            payload={k: v for k, v in payload.items() if k != "summary_work"},
        )
        cases = outcome["zero_work_cases"]
        for case_id, case in cases.items():
            zero = case["payload"]

            def reject_case(label: str, reason: str, **changes: object) -> None:
                reject(
                    f"{case_id}-{label}",
                    reason,
                    zero_work_cases={**cases, case_id: {**case, **changes}},
                )

            for key, value in (
                ("persisted", not zero["persisted"]),
                ("chunks_summarized", 1),
                ("semantic_vectors_written", True),
                ("cancelled", not zero.get("cancelled", False)),
            ):
                reject_case(key, "tools_injected_zero_work", payload={**zero, key: value})
            if "cancelled" in zero:
                reject_case(
                    "no-cancel",
                    "tools_injected_zero_work",
                    payload={k: v for k, v in zero.items() if k != "cancelled"},
                )
            else:
                reject_case(
                    "false-cancel",
                    "tools_injected_write_payload",
                    payload={**zero, "cancelled": False},
                )
            for key in ("summary_chunks_attempted", "summary_missing_chunks", "limit"):
                reject_case(
                    key, "tools_injected_write_payload", payload={**zero, key: zero[key] + 1}
                )
                reject_case(
                    f"{key}-type",
                    "tools_injected_write_payload",
                    payload={**zero, key: float(zero[key])},
                )
            for label, work in work_changes(zero).items():
                reject_case(
                    f"work-{label}", "tools_injected_work", payload={**zero, "summary_work": work}
                )
            reject_case(
                "generated-and-committed",
                "tools_injected_work",
                payload={
                    **zero,
                    "summary_work": {
                        **zero["summary_work"],
                        "generation_calls": 1,
                        "generation_targets": 1,
                        "generated_targets": 1,
                        "summaries_committed": 1,
                    },
                },
            )
            reject_case(
                "no-work",
                "tools_injected_work",
                payload={k: v for k, v in zero.items() if k != "summary_work"},
            )
            for label, value in (("one", 1), ("bool", False), ("float", 0.0)):
                reject_case(
                    f"provider-{label}", "tools_injected_zero_work", provider_requests=value
                )
            reject_case("storage", "tools_injected_zero_work", storage_unchanged=False)
            reject_case("storage-type", "tools_injected_zero_work", storage_unchanged=1)
            reject_case("error", "tools_injected_zero_work", is_error=True)
            reject_case("text", "tools_injected_zero_work", text_matches=False)
            if case_id != sync_id:
                reject_case("wire", "tools_summary_zero_work_worker_fields", session="source")
                continue
            for key, value in (
                ("result_present", False),
                ("structured_present", False),
                ("rpc_error_code", -32601),
            ):
                reject_case(key, "tools_case_envelope", **{key: value})
            reject_case("code", "tools_injected_frame", code="cancelled")
            reject(
                "missing-code",
                "tools_summary_zero_work_frame",
                zero_work_cases={
                    **cases,
                    sync_id: {k: v for k, v in case.items() if k != "code"},
                },
            )
            reject_case("session", "tools_injected_frame", session="other")
            reject_case("response", "tools_request_correlation", response_id=7)
            reject_case("gap", "tools_injected_frame", request_id=7, response_id=7)
            reject_case("repeated", "tools_injected_frame", request_id=5, response_id=5)
            reject_case("request-type", "tools_request_correlation", request_id=6.0)
        reject("bad-nested-digest", "tools_injected_frame", bad_nested_digest=True)
        reject(
            "shifted-pair",
            "tools_injected_frame",
            request_id=15,
            response_id=15,
            zero_work_cases={
                **cases,
                sync_id: {**cases[sync_id], "request_id": 16, "response_id": 16},
            },
        )
    if name == "summarize_sample":
        file = payload["files"][0]

        def reject_file(label: str, reason: str, **changes: object) -> None:
            reject(label, reason, payload={**payload, "files": [{**file, **changes}]})

        reject("total", "tools_injected_success", payload={**payload, "total_chunks": 0})
        reject_file("chunk-count", "tools_injected_targets", chunk_count=0)
        reject_file("attempted-type", "tools_injected_targets", chunks_attempted=1.0)
        reject_file("blocked", "tools_injected_targets", blocked_call_reason="fixture")
        reject_file("authority", "tools_injected_targets", authoritative_chunks=2)
        reject_file("written", "tools_injected_success", summaries_written=0)
        reject_file("returned", "tools_injected_success", summaries=[])
        work = file["summary_work"]
        for key in (
            "generation_calls",
            "generation_targets",
            "generated_targets",
            "summaries_committed",
        ):
            reject_file(key, "tools_injected_work", summary_work={**work, key: work[key] + 1})
        reject_file(
            "local",
            "tools_injected_targets",
            local_descriptions=[
                {
                    "chunk_id": "fixture",
                    "description": "fixture",
                    "origin": "local_syntax",
                    "template_revision": "fixture",
                }
            ],
        )
    if variant == "fallback_overwrite" or name == "write_summaries":
        # Synthetic v1 control only. Keep the old wire shape and effect together.
        legacy = deepcopy({**outcome, "schema": "mcp_protocol_tools_injected_effect.v1"})
        legacy_schema = legacy["output_schema"]
        if variant == "fallback_overwrite":
            reject("no-recovery", "tools_injected_storage", provider_requests={"batch": 1})
            overwritten = {
                "summary_overwritten": True,
                "semantic_mapping_removed": True,
                "storage_after": {
                    "obsolete_summary": False,
                    "updated_summary": True,
                    "old_fingerprint": False,
                    "mapping_present": False,
                    "point_id": None,
                },
            }
            reject("old-effect", "tools_injected_storage", **overwritten)
            reject("old-write", "tools_injected_writes", **overwritten, summary_write_attempts=1)
            legacy.update(overwritten)
            for key in ("local_descriptions", "summary_work"):
                del legacy["payload"]["files"][0][key]
        else:
            del legacy_schema["oneOf"][8]["properties"]["summary_work"]
            del legacy["payload"]["summary_work"]
            for case in legacy["zero_work_cases"].values():
                del case["payload"]["summary_work"]
        for key in ("queue_work", "queue_settlements", "summary_write_attempts"):
            del legacy[key]
        for key in ("storage_before", "storage_after"):
            del legacy[key]["point_id"]

        def read_historical(root: Path) -> dict:
            witness = load(root / filename)
            verify_historical_tools_injected_effect(witness, name, variant, era, legacy_schema)
            return witness

        old = write_copy("historical", legacy)
        historical = read_historical(old)
        assert (
            tools_case_projection(
                row["case_id"],
                historical,
                historical,
                legacy_schema,
                omit_legacy_injected_rpc=True,
            )
            == row
        )
        if name == "write_summaries":
            rows = verify_tools_summary_zero_work(checked, schema)
            assert rows == verify_tools_summary_zero_work(
                historical, legacy_schema, historical=True
            )
            for projected in rows:
                if projected["case_id"] == sync_id:
                    assert projected["exclusion"] is None and projected["result_present"] is True
                else:
                    assert projected["exclusion"] == "shape_only_no_task_retrieval"
                    assert (
                        projected["fixture"] == "direct_summary_worker"
                        and "result_present" not in projected
                    )
        with pytest.raises(ReceiptError, match="^tools_injected_identity$"):
            read_current(old)
        substituted = write_copy(
            "historical-unchanged",
            {
                **legacy,
                "summary_overwritten": False,
                "semantic_mapping_removed": False,
                "storage_after": legacy["storage_before"],
            },
        )
        with pytest.raises(ReceiptError, match="^tools_injected_storage$"):
            read_historical(substituted)
        restored = write_copy("historical-restored", historical)
        assert (old / filename).read_bytes() == (restored / filename).read_bytes()
        assert read_historical(restored) == historical

    restored = write_copy("restored", checked)
    assert (original / filename).read_bytes() == (restored / filename).read_bytes()
    assert read_current(restored) == checked
