"""Fresh installed STDIO effects against isolated local protocol services."""

import json
import os
import secrets
import sqlite3
import threading
from collections import Counter
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from scripts import semantic_canary as canary
from scripts.protocol_receipts import (
    digest,
    load,
    projection_digest,
    publish,
    tools_matrix_invocation,
    verify_tools_installed_summary_refusal,
)
from tests.integration.test_qdrant_auth_container import authenticated_qdrant  # noqa: F401
from tests.integration.test_semantic_canary_container import DIMENSION, MODEL, loopback_provider
from tests.mcp_tool_effect_evidence import frame_link, open_effect_wire, tool_frame
from tests.test_mcp2_stdio_wire import MODERN_META
from tests.test_mcp_tool_output_matrix import CATALOG

pytestmark = pytest.mark.requires_network


@contextmanager
def serving(server):
    """Serve one disposable loopback endpoint with bounded teardown."""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


@pytest.fixture
def effect_services(request):
    """Count server traffic independently from fresh-reader traffic."""
    if not tools_matrix_invocation():
        pytest.skip("requires the admitted TOOLS qualification environment")
    qdrant, qdrant_key = request.getfixturevalue("authenticated_qdrant")
    token = secrets.token_urlsafe(24)
    counters = Counter()
    lock = threading.Lock()
    refuse_query = threading.Event()

    def record(operation):
        with lock:
            counters[operation] += 1

    def snapshot():
        with lock:
            return counters.copy()

    class QdrantRelay(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def forward(self):
            record("qdrant_ingress")
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            response = httpx.request(
                self.command,
                qdrant + self.path,
                content=body,
                headers={
                    key: value
                    for key, value in self.headers.items()
                    if key.lower() in {"api-key", "content-type"}
                },
                timeout=10,
                trust_env=False,
            )
            if response.is_success:
                record("qdrant")
            self.send_response(response.status_code)
            self.send_header(
                "Content-Type", response.headers.get("Content-Type", "application/json")
            )
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = forward

    relay = ThreadingHTTPServer(("127.0.0.1", 0), QdrantRelay)
    provider = loopback_provider(
        token, observe=record, mode=lambda: "refuse" if refuse_query.is_set() else "ok"
    )
    with serving(relay) as qdrant_url, serving(provider) as provider_url:
        yield qdrant, qdrant_url, qdrant_key, provider_url + "/v1", token, snapshot, refuse_query


def published_database(root):
    [record] = load(root / "registry.json").values()
    return Path(record["index_path"])


def published_generation(root):
    [record] = load(root / "registry.json").values()
    return projection_digest(record["index_generation"])


def published_commit(root):
    [record] = load(root / "registry.json").values()
    return record["last_indexed_commit"]


def rows(database, sql, arguments=()):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as reader:
        return reader.execute(sql, arguments).fetchall()


def qdrant_points(url, key, collection, point_ids):
    with httpx.Client(trust_env=False, timeout=5) as client:
        response = client.post(
            f"{url}/collections/{collection}/points",
            headers={"api-key": key},
            json={"ids": point_ids, "with_payload": True, "with_vector": True},
        )
    if response.status_code == 404:
        return []
    response.raise_for_status()
    return response.json()["result"]


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_packaged_tool_effects(tmp_path, era, effect_services):
    qdrant, relay, qdrant_key, provider, token, counters, refuse_query = effect_services
    install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    entrypoint = install["entrypoint"]
    assert digest(Path(entrypoint)) == install["entrypoint_sha256"]
    assert digest(Path(install["wheel"])) == install["wheel_sha256"]
    root = tmp_path / "backend"
    root.mkdir(mode=0o700)
    (root / "mcp_server.log").symlink_to(os.devnull)
    repo = canary.create_repository(root)
    nested = repo / "nested"
    nested.mkdir()
    canary.run_quiet(
        ["git", "mv", "catalog.py", "nested/catalog.py"],
        cwd=repo,
        env=canary.git_env(root),
        code="fixture_move",
    )
    canary.run_quiet(
        [
            "git",
            "-c",
            "user.name=Tools Test",
            "-c",
            "user.email=tools@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Nest synthetic source",
        ],
        cwd=repo,
        env=canary.git_env(root),
        code="fixture_commit",
    )
    profile_id = "tools-effects"
    env = canary.server_env(
        root,
        qdrant_url=relay,
        qdrant_key=qdrant_key,
        profile_id=profile_id,
        profile=canary.build_profile(
            model=MODEL,
            dimension=DIMENSION,
            embedder_url=provider,
            enrichment_url=provider,
            enrichment_model="chat",
            key_env=canary.DEFAULT_EMBEDDER_KEY_ENV,
        ),
        key_env=canary.DEFAULT_EMBEDDER_KEY_ENV,
        embedder_key=token,
    )
    env.update(
        {
            "MCP_MAX_PLUGIN_WORKERS": "2",
            "MCP_MAX_MEMORY_MB": "512",
            "PYTHONNOUSERSITE": "1",
            "MCP_PROTOCOL_STARTUP_WITNESS": "1",
            "OMP_NUM_THREADS": "2",
            "OPENBLAS_NUM_THREADS": "2",
            "MKL_NUM_THREADS": "2",
            "RAYON_NUM_THREADS": "2",
        }
    )
    canary.run_quiet(
        [entrypoint, "repository", "register", str(repo), "--no-auto-sync", "--no-artifacts"],
        cwd=root,
        env=env,
        code="fixture_register",
    )
    observations = {}
    sessions = {}
    modern = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if modern else {}

    async def catalog(wire, session):
        if modern:
            reply = await wire.call("server/discover", metadata)
            assert era in reply["result"]["supportedVersions"]
            assert "tasks" not in reply["result"]["capabilities"]
        else:
            assert await wire.initialize(era) == era
        listed = await wire.list_schemas(metadata)
        sessions[session] = wire.session
        assert tuple(t["name"] for t in listed) == CATALOG
        for tool in listed:
            optional_task = not modern and tool["name"] in {"reindex", "write_summaries"}
            assert tool.get("execution") == ({"taskSupport": "optional"} if optional_task else None)
        return {t["name"]: t["outputSchema"] for t in listed}

    async def observe(wire, name, outcome, arguments, *, error=False, task=False):
        before = counters()
        params = {**metadata, "name": name, "arguments": arguments}
        if task:
            params["task"] = {"ttl": 60_000}
        reply = await wire.call("tools/call", params)
        result = reply["result"]
        payload = result["structuredContent"]
        assert result["isError"] is error
        assert all(key not in json.dumps(reply) for key in (token, qdrant_key))
        record = {
            **tool_frame(session, wire.sequence, reply, schemas[name]),
            "provider_and_qdrant_requests": dict(counters() - before),
        }
        case_id = f"tools.{name}.{'task' if task else 'sync'}.{outcome}"
        assert case_id not in observations
        observations[case_id] = record
        return payload, record

    session = "cold"
    async with open_effect_wire(install, root, env) as cold:
        schemas = await catalog(cold, session)
        directories = set((root / "indexes").rglob("*"))
        status, record = await observe(cold, "get_status", "configured_cold", {})
        assert [row["readiness"] for row in status["repositories"]] == ["missing_index"]
        record["readiness"] = "missing_index"
        record["storage_entries_created"] = len(set((root / "indexes").rglob("*")) - directories)
        assert record["storage_entries_created"] == 0
        assert record["provider_and_qdrant_requests"] == {}
        assert status["features"]["semantic_search_configured"] is True
        assert status["features"]["semantic_indexer_active"] is False
        record["semantic_active"] = False
        for name, arguments in (
            ("symbol_lookup", {"symbol": "available_balance", "repository": str(repo)}),
            ("search_code", {"query": "available_balance", "repository": str(repo)}),
            ("write_summaries", {}),
            ("summarize_sample", {}),
            ("reindex", {"path": str(repo / "balance.py")}),
        ):
            payload, record = await observe(cold, name, "missing_index", arguments, error=True)
            expected = {
                "symbol_lookup": "index_unavailable",
                "search_code": "index_unavailable",
                "write_summaries": "missing_index",
                "summarize_sample": "missing_index",
                "reindex": "full_rebuild_required",
            }
            assert payload["code"] == expected[name]
            if name == "search_code":
                readiness = payload["readiness"]
                assert readiness["state"] == "missing_index" and readiness["ready"] is False
                assert payload["query"] == arguments["query"]
                assert payload["safe_fallback"] == "native_search"
                assert (
                    readiness["remediation"] and payload["remediation"] == readiness["remediation"]
                )
                record["readiness_state"] = readiness["state"]
                record["query_matches"] = True
                record["remediation_matches"] = True

    session = "builder"
    async with open_effect_wire(install, root, env) as builder:
        schemas = await catalog(builder, session)
        initial, record = await observe(
            builder, "reindex", "initial_embedding", {"repository": str(repo)}
        )
        assert initial["mode"] == "staged_full" and initial["mutation_performed"]
        counts = record["provider_and_qdrant_requests"]
        assert counts.get("index_embedding", 0) > 0 and counts.get("qdrant", 0) > 0

    database = published_database(root)
    generation = published_generation(root)
    query, expected_file = canary.QUERIES[0]
    source = repo / expected_file

    session = "ready"
    async with open_effect_wire(install, root, env) as ready:
        schemas = await catalog(ready, session)
        for variant in ("configured_ready", "configured_warm"):
            status, record = await observe(ready, "get_status", variant, {})
            status_row = canary.find_status_row(status)
            assert status_row["readiness"] == "ready" and status_row["semantic_ready"]
            if variant == "configured_ready":
                assert record["provider_and_qdrant_requests"].get("qdrant", 0) > 0
            else:
                assert record["provider_and_qdrant_requests"] == {}
            assert published_database(root) == database and published_generation(root) == generation
            record["readiness"] = "ready"
            record["semantic_ready"] = status_row["semantic_ready"]

        if modern:
            task_list = await ready.call("tasks/list", metadata)
            assert task_list["error"]["code"] == -32601 and "result" not in task_list
            observations["tools.tasks_list.task.unexposed"] = {
                **frame_link(session, ready.sequence, task_list),
                "rpc_error_code": -32601,
            }
        else:
            refusal, _ = await observe(
                ready,
                "reindex",
                "whole_repository_refusal",
                {"repository": str(repo)},
                error=True,
                task=True,
            )
            assert refusal["code"] == "task_scope_unsupported"
            assert refusal["mutation_performed"] is False

        scoped = {"repository": str(repo)}
        missing_query = "zztoolsfixturemiss917206"
        empty, empty_record = await observe(
            ready,
            "search_code",
            "ready_empty",
            {**scoped, "query": missing_query, "include_source_metadata": True},
        )
        assert empty["results"] == [] and empty["query"] == missing_query
        assert empty["readiness"]["state"] == "ready" and empty["readiness"]["ready"] is True
        assert empty["readiness"]["current_commit"] == empty["readiness"]["last_indexed_commit"]
        assert published_generation(root) == generation
        empty_record["query_matches"] = True
        empty_record["readiness_state"] = "ready"
        empty_record["commits_match"] = True
        lexical, record = await observe(
            ready, "search_code", "lexical_effects", {**scoped, "query": "available_balance"}
        )
        record["fixture_file_hits"] = sum(
            Path(hit["file"]).name == expected_file for hit in lexical["results"]
        )
        assert record["fixture_file_hits"] > 0
        assert record["provider_and_qdrant_requests"] == {}
        semantic, record = await observe(
            ready, "search_code", "semantic_effects", {**scoped, "query": query, "semantic": True}
        )
        collection = canary.check_search(semantic, expected_file, profile_id)
        assert (
            semantic["query"] == query and semantic["semantic_fallback_status"] == "not_attempted"
        )
        validator = Draft202012Validator(schemas["search_code"])
        for refusal_code, refusal_status in (
            ("semantic_not_ready", "refused_not_ready"),
            ("semantic_search_failed", "failed_runtime"),
        ):
            assert not validator.is_valid(
                {
                    "error": "Missing parameter",
                    "details": "Query required",
                    "code": refusal_code,
                    "results": semantic["results"],
                }
            )
            assert not validator.is_valid({**semantic, "semantic_fallback_status": refusal_status})
        success_without_code = {key: value for key, value in semantic.items() if key != "code"}
        assert validator.is_valid(success_without_code)
        assert validator.is_valid({**success_without_code, "code": "ok"})
        record["query_matches"] = True
        record["semantic_fallback_status"] = semantic["semantic_fallback_status"]
        record["fixture_file_hits"] = sum(
            Path(hit["file"]).name == expected_file for hit in semantic["results"]
        )
        record["profile_sha256"] = projection_digest(profile_id)
        record["collection_sha256"] = projection_digest(collection)
        assert record["provider_and_qdrant_requests"].get("query_embedding", 0) > 0
        assert record["provider_and_qdrant_requests"].get("qdrant", 0) > 0
        refuse_query.set()
        try:
            refused, record = await observe(
                ready,
                "search_code",
                "provider_refused",
                {**scoped, "query": query, "semantic": True},
                error=True,
            )
        finally:
            refuse_query.clear()
        assert refused["code"] == "semantic_search_failed"
        assert refused["semantic_fallback_status"] == "failed_runtime"
        assert refused["results"] == [] and refused["semantic_profile_id"] == profile_id
        assert record["provider_and_qdrant_requests"].get("query_embedding", 0) > 0
        assert not Draft202012Validator(schemas["search_code"]).is_valid(
            {**refused, "code": "semantic_not_ready"}
        )

        with closing(sqlite3.connect(database)) as seed:
            links = seed.execute(
                "SELECT profile_id, chunk_id, point_id, collection FROM semantic_points"
            ).fetchall()
            assert links
            seed.execute("DELETE FROM semantic_points")
            seed.commit()
            try:
                not_ready, record = await observe(
                    ready,
                    "search_code",
                    "vectors_unlinked",
                    {**scoped, "query": query, "semantic": True},
                    error=True,
                )
            finally:
                seed.executemany(
                    "INSERT INTO semantic_points(profile_id, chunk_id, point_id, collection) "
                    "VALUES (?, ?, ?, ?)",
                    links,
                )
                seed.commit()
        assert not_ready["code"] == "semantic_not_ready" and not_ready["results"] == []
        assert not_ready["semantic_source"] == "semantic"
        assert not_ready["semantic_profile_id"] == profile_id and not_ready["remediation"]
        assert not_ready["semantic_fallback_status"] == "refused_not_ready"
        assert not_ready["semantic_readiness"]["state"] == "vectors_missing"
        assert record["provider_and_qdrant_requests"].get("query_embedding", 0) == 0
        assert not Draft202012Validator(schemas["search_code"]).is_valid(
            {**not_ready, "semantic_fallback_status": "failed_runtime"}
        )

        [(file_id,)] = rows(
            database, "SELECT id FROM files WHERE relative_path = ?", (expected_file,)
        )
        keys = rows(database, "SELECT chunk_id FROM code_chunks WHERE file_id = ?", (file_id,))
        assert keys
        with closing(sqlite3.connect(database)) as seed:
            seed.execute(
                "UPDATE chunk_summaries SET summary_text = ?, prompt_fingerprint = ? WHERE file_id = ?",
                ("Synthetic obsolete summary.", "tools-obsolete", file_id),
            )
            seed.commit()

        def derived():
            summaries = rows(
                database,
                "SELECT chunk_hash, summary_text, prompt_fingerprint "
                "FROM chunk_summaries WHERE file_id = ? ORDER BY chunk_hash",
                (file_id,),
            )
            mapping = rows(
                database,
                "SELECT chunk_id, point_id FROM semantic_points "
                "WHERE collection = ? ORDER BY chunk_id, point_id",
                (collection,),
            )
            vectors = qdrant_points(
                qdrant, qdrant_key, collection, sorted({pid for _, pid in mapping})
            )
            return summaries, mapping, sorted(vectors, key=lambda point: point["id"])

        before = derived()
        assert before[0] and all(row[2] == "tools-obsolete" for row in before[0])
        source_keys = {key for (key,) in keys}
        previous_ids = sorted({pid for key, pid in before[1] if key in source_keys})
        assert previous_ids and set(previous_ids) <= {p["id"] for p in before[2]}

        def record_unchanged(record):
            after = derived()
            assert after == before and published_database(root) == database
            record["derived_state_unchanged"] = True
            record["storage_before"] = {
                "obsolete_summaries": len(before[0]),
                "semantic_links": len(before[1]),
                "qdrant_points": len(before[2]),
            }
            record["storage_after"] = {
                "obsolete_summaries": len(after[0]),
                "semantic_links": len(after[1]),
                "qdrant_points": len(after[2]),
            }

        warmup, record = await observe(
            ready,
            "search_code",
            "configured_warmup_refusal",
            {**scoped, "query": "available_balance"},
        )
        assert warmup["results"] and status["summarization"]["available"] is False
        assert record["provider_and_qdrant_requests"] == {}
        record_unchanged(record)
        record["writer_available"] = False
        for name, outcome, args in (
            ("write_summaries", "configured_writer_refusal", scoped),
            (
                "summarize_sample",
                "configured_read_refusal",
                {"paths": [str(source)], "persist": False},
            ),
            (
                "summarize_sample",
                "configured_write_refusal",
                {"paths": [str(source)], "persist": True},
            ),
        ):
            _, record = await observe(ready, name, outcome, args, error=True)
            verify_tools_installed_summary_refusal(
                f"tools.{name}.sync.{outcome}", record, schemas[name]
            )
            assert record["provider_and_qdrant_requests"] == {}
            record_unchanged(record)
            record["refusal"] = "summarization_unavailable"
        if not modern:
            _, record = await observe(
                ready,
                "write_summaries",
                "configured_writer_refusal",
                scoped,
                error=True,
                task=True,
            )
            verify_tools_installed_summary_refusal(
                "tools.write_summaries.task.configured_writer_refusal",
                record,
                schemas["write_summaries"],
            )
            assert record["provider_and_qdrant_requests"] == {}
            record_unchanged(record)
            record["refusal"] = "summarization_unavailable"

        source.unlink()
        canary.run_quiet(
            [
                "git",
                "-c",
                "user.name=Tools Test",
                "-c",
                "user.email=tools@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qam",
                "Remove synthetic source",
            ],
            cwd=repo,
            env=env,
            code="fixture_commit",
        )
        rebuilt, record = await observe(ready, "reindex", "delete_source", scoped)
        assert rebuilt["mode"] == "staged_full" and rebuilt["mutation_performed"]
        replacement = published_database(root)
        replaced_generation = published_generation(root)
        assert replacement != database
        assert replaced_generation != generation
        assert (
            rows(replacement, "SELECT id FROM files WHERE relative_path = ?", (expected_file,))
            == []
        )
        for (chunk_id,) in keys:
            assert (
                rows(replacement, "SELECT 1 FROM chunk_summaries WHERE chunk_hash = ?", (chunk_id,))
                == []
            )
            assert (
                rows(replacement, "SELECT 1 FROM semantic_points WHERE chunk_id = ?", (chunk_id,))
                == []
            )
        new_mapping = rows(replacement, "SELECT DISTINCT collection, point_id FROM semantic_points")
        assert new_mapping
        new_collections = {new_collection for new_collection, _ in new_mapping}
        assert collection not in new_collections
        for new_collection in new_collections:
            assert qdrant_points(qdrant, qdrant_key, new_collection, previous_ids) == []
        record.update(
            {
                "generation_replaced": True,
                "generation_before_sha256": generation,
                "generation_after_sha256": replaced_generation,
                "removed_summaries": len(before[0]),
                "removed_source_points_from_active_generation": len(previous_ids),
                "retained_old_generation_points": len(
                    qdrant_points(qdrant, qdrant_key, collection, previous_ids)
                ),
            }
        )

        def catalog_derivatives(index):
            return rows(
                index,
                """
                SELECT c.chunk_id, c.content, s.prompt_fingerprint, p.collection, p.point_id
                FROM files f JOIN code_chunks c ON c.file_id = f.id
                JOIN chunk_summaries s ON s.chunk_hash = c.chunk_id
                JOIN semantic_points p ON p.chunk_id = c.chunk_id
                WHERE f.relative_path = 'nested/catalog.py' AND p.profile_id = ?
                ORDER BY c.line_start, c.line_end, c.chunk_id
            """,
                (profile_id,),
            )

        def catalog_points(derivatives):
            return {
                name: sorted(
                    qdrant_points(
                        qdrant,
                        qdrant_key,
                        name,
                        sorted(
                            {
                                point_id
                                for _, _, _, collection_name, point_id in derivatives
                                if collection_name == name
                            }
                        ),
                    ),
                    key=lambda point: point["id"],
                )
                for name in {row[3] for row in derivatives}
            }

        original_catalog = catalog_derivatives(replacement)
        original_points = catalog_points(original_catalog)
        assert original_catalog and all(original_points.values())
        target = nested / "catalog.py"
        target.write_text(target.read_text() + "\ndef tools_amended_source():\n    return 917206\n")
        canary.run_quiet(
            [
                "git",
                "-c",
                "user.name=Tools Test",
                "-c",
                "user.email=tools@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qam",
                "Amend synthetic source",
            ],
            cwd=repo,
            env=env,
            code="fixture_commit",
        )
        amended, record = await observe(ready, "reindex", "amend_source", scoped)
        assert amended["mode"] == "staged_full" and amended["mutation_performed"]
        amended_database = published_database(root)
        amended_generation = published_generation(root)
        amended_commit = published_commit(root)
        assert amended_database != replacement and amended_generation != replaced_generation
        amended_catalog = catalog_derivatives(amended_database)
        amended_points = catalog_points(amended_catalog)
        amended_rows = [row for row in amended_catalog if "tools_amended_source" in row[1]]
        assert amended_rows and all(row[2] for row in amended_rows)
        assert amended_points.keys().isdisjoint(original_points)
        previous_catalog_ids = {row[4] for row in original_catalog}
        replacement_ids = {row[4] for row in amended_rows} - previous_catalog_ids
        assert replacement_ids
        assert replacement_ids <= {
            point["id"] for points in amended_points.values() for point in points
        }
        assert catalog_points(original_catalog) == original_points
        record.update(
            generation_replaced=True,
            generation_before_sha256=replaced_generation,
            generation_after_sha256=amended_generation,
            original_collections_sha256=projection_digest(sorted(original_points)),
            amended_collections_sha256=projection_digest(sorted(amended_points)),
            original_derivatives_sha256=projection_digest(original_catalog),
            amended_derivatives_sha256=projection_digest(amended_catalog),
            replacement_points=len(replacement_ids),
        )

        merged, record = await observe(
            ready, "reindex", "scoped_merge", {**scoped, "path": str(nested)}
        )
        assert merged["mode"] == "merge" and merged["mutation_performed"]
        assert merged["semantic_blocker"] is None
        merged_database = published_database(root)
        merged_generation = published_generation(root)
        assert merged_database != amended_database
        assert merged_generation != amended_generation
        assert rows(
            merged_database, "SELECT 1 FROM files WHERE relative_path = 'nested/catalog.py'"
        )
        record["generation_replaced"] = True
        record["generation_before_sha256"] = amended_generation
        record["generation_after_sha256"] = merged_generation
        merged_catalog = catalog_derivatives(merged_database)
        merged_points = catalog_points(merged_catalog)
        assert merged_catalog and merged_points and published_commit(root) == amended_commit
        assert {row[0] for row in amended_rows} <= {row[0] for row in merged_catalog}
        assert replacement_ids <= {
            point["id"] for points in merged_points.values() for point in points
        }
        record["collections_sha256"] = projection_digest(sorted(merged_points))
        record["collections_reused"] = merged_points.keys() == amended_points.keys()
        record["same_commit"] = True
        record["same_commit_point_membership"] = True
        for label, points_by_collection in (("amended", amended_points), ("merged", merged_points)):
            matching = sorted(
                (
                    point
                    for points in points_by_collection.values()
                    for point in points
                    if point["id"] in replacement_ids
                ),
                key=lambda point: point["id"],
            )
            assert {point["id"] for point in matching} == replacement_ids
            record[f"{label}_point_values_sha256"] = projection_digest(matching)

        if not modern:
            before_task_requests = counters()
            reply = await ready.call(
                "tools/call",
                {
                    "name": "reindex",
                    "arguments": {"path": str(nested / "catalog.py")},
                    "task": {"ttl": 60_000},
                },
            )
            assert "task" in reply["result"], {
                "fields": sorted(reply["result"]),
                "code": reply["result"].get("structuredContent", {}).get("code"),
            }
            assert reply["result"]["task"]["status"] == "working"
            observations["tools.reindex.task.file_admission"] = {
                **frame_link(session, ready.sequence, reply),
                "admitted": True,
            }

    if not modern:
        # The installed runner waits for active work when the client closes stdin.
        # Attribute final effects across that shutdown, independently of admission.
        task_record = observations["tools.reindex.task.file_admission"]
        task_record["provider_and_qdrant_requests_after_admission"] = dict(
            counters() - before_task_requests
        )
        database_after_task = published_database(root)
        task_record["generation_before_sha256"] = merged_generation
        task_record["generation_after_sha256"] = published_generation(root)
        settled_catalog = catalog_derivatives(database_after_task)
        settled_points = catalog_points(settled_catalog)
        active_ids = {point["id"] for points in settled_points.values() for point in points}
        assert replacement_ids <= active_ids and published_commit(root) == amended_commit
        task_record["active_semantic_points"] = len(active_ids)
        task_record["published_commit_unchanged"] = True
        task_record["active_collections_sha256"] = projection_digest(sorted(settled_points))
        task_record["active_point_values_sha256"] = projection_digest(settled_points)

    evidence = {
        "schema": "mcp_protocol_tools_packaged_effects.v3",
        "source_revision": install["source_revision"],
        "wheel_sha256": install["wheel_sha256"],
        "protocol": era,
        "fixture": "configured_loopback_qdrant",
        "evidence_kind": "packaged_stdio",
        "injections": 0,
        "sessions": sessions,
        "cases": observations,
    }
    evidence["projection_sha256"] = projection_digest(evidence)
    publish(Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"]) / f"tools-effects-{era}.json", evidence)
