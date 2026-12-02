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
from scripts.protocol_receipts import digest, load, projection_digest, publish
from tests.integration.test_qdrant_auth_container import authenticated_qdrant  # noqa: F401
from tests.integration.test_semantic_canary_container import DIMENSION, MODEL, loopback_provider
from tests.smoke.test_mcp_pmcp_consumer import open_wire
from tests.test_mcp2_stdio_wire import MODERN_META
from tests.test_mcp_tool_output_matrix import CATALOG, assert_single_match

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
    if os.environ.get("MCP_PROTOCOL_PHASE") != "TOOLS":
        pytest.skip("requires the admitted TOOLS qualification environment")
    qdrant, qdrant_key = request.getfixturevalue("authenticated_qdrant")
    token = secrets.token_urlsafe(24)
    counters = Counter()
    lock = threading.Lock()
    refuse_query = threading.Event()
    refuse_preflight = threading.Event()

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
            if refuse_preflight.is_set() and self.command == "GET" and self.path == "/collections":
                record("qdrant_list_refused")
                self.send_error(503)
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            response = httpx.request(
                self.command, qdrant + self.path, content=body,
                headers={key: value for key, value in self.headers.items()
                         if key.lower() in {"api-key", "content-type"}},
                timeout=10, trust_env=False,
            )
            if response.is_success:
                record("qdrant")
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = forward

    relay = ThreadingHTTPServer(("127.0.0.1", 0), QdrantRelay)
    provider = loopback_provider(
        token, observe=record, mode=lambda: "refuse" if refuse_query.is_set() else "ok"
    )
    with serving(relay) as qdrant_url, serving(provider) as provider_url:
        yield (qdrant, qdrant_url, qdrant_key, provider_url + "/v1", token, snapshot,
               refuse_query, refuse_preflight)


def published_database(root):
    [record] = load(root / "registry.json").values()
    return Path(record["index_path"])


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
    qdrant, relay, qdrant_key, provider, token, counters, refuse_query, refuse_preflight = effect_services
    install = load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
    entrypoint = install["entrypoint"]
    assert digest(Path(entrypoint)) == install["entrypoint_sha256"]
    assert digest(Path(install["wheel"])) == install["wheel_sha256"]
    root = tmp_path / "backend"
    root.mkdir(mode=0o700)
    (root / "mcp_server.log").symlink_to(os.devnull)
    repo = canary.create_repository(root)
    profile_id = "tools-effects"
    env = canary.server_env(
        root,
        qdrant_url=relay,
        qdrant_key=qdrant_key,
        profile_id=profile_id,
        profile=canary.build_profile(
            model=MODEL, dimension=DIMENSION, embedder_url=provider,
            enrichment_url=provider, enrichment_model="chat", key_env=canary.DEFAULT_EMBEDDER_KEY_ENV,
        ),
        key_env=canary.DEFAULT_EMBEDDER_KEY_ENV,
        embedder_key=token,
    )
    env.update({
        "MCP_MAX_PLUGIN_WORKERS": "2", "MCP_MAX_MEMORY_MB": "512",
        "PYTHONNOUSERSITE": "1", "MCP_PROTOCOL_STARTUP_WITNESS": "1",
        "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "2",
        "MKL_NUM_THREADS": "2", "RAYON_NUM_THREADS": "2",
    })
    canary.run_quiet(
        [entrypoint, "repository", "register", str(repo), "--no-auto-sync", "--no-artifacts"],
        cwd=root, env=env, code="fixture_register",
    )
    observations = {}
    modern = era == "2026-07-28"
    metadata = {"_meta": MODERN_META} if modern else {}

    async def catalog(wire):
        if modern:
            reply = await wire.call("server/discover", metadata)
            assert era in reply["result"]["supportedVersions"]
        else:
            assert await wire.initialize(era) == era
        listed = (await wire.call("tools/list", metadata))["result"]["tools"]
        assert tuple(t["name"] for t in listed) == CATALOG
        return {t["name"]: t["outputSchema"] for t in listed}

    async def observe(wire, name, outcome, arguments, *, error=False):
        before = counters()
        reply = await wire.call("tools/call", {**metadata, "name": name, "arguments": arguments})
        result = reply["result"]
        payload = result["structuredContent"]
        assert result["isError"] is error
        decoded = json.loads(result["content"][0]["text"])
        assert decoded == payload or isinstance(decoded, list) and payload == {"results": decoded}
        assert_single_match(schemas[name], payload)
        assert all(key not in json.dumps(reply) for key in (token, qdrant_key))
        record = {
            "provider_and_qdrant_requests": dict(counters() - before),
            "is_error": error,
            "code": payload.get("code"),
        }
        case_id = f"tools.{name}.sync.{outcome}"
        assert case_id not in observations
        observations[case_id] = record
        return payload, record

    async with open_wire([entrypoint, "stdio"], root, env, install=install) as cold:
        schemas = await catalog(cold)
        status, record = await observe(cold, "get_status", "configured_cold", {})
        assert [row["readiness"] for row in status["repositories"]] == ["missing_index"]
        record["readiness"] = "missing_index"
        for name, arguments in (
            ("symbol_lookup", {"symbol": "available_balance"}),
            ("search_code", {"query": "available_balance"}),
            ("write_summaries", {}),
            ("summarize_sample", {}),
            ("reindex", {"path": str(repo / "balance.py")}),
        ):
            payload, _ = await observe(cold, name, "missing_index", arguments, error=True)
            expected = {
                "symbol_lookup": "index_unavailable",
                "search_code": "index_unavailable",
                "write_summaries": "missing_index",
                "summarize_sample": "missing_index",
                "reindex": "full_rebuild_required",
            }
            assert payload["code"] == expected[name]

    async with open_wire([entrypoint, "stdio"], root, env, install=install) as builder:
        schemas = await catalog(builder)
        initial, record = await observe(builder, "reindex", "initial_embedding", {"repository": str(repo)})
        assert initial["mode"] == "staged_full" and initial["mutation_performed"]
        counts = record["provider_and_qdrant_requests"]
        assert counts.get("index_embedding", 0) > 0 and counts.get("qdrant", 0) > 0

    database = published_database(root)
    query, expected_file = canary.QUERIES[0]
    source = repo / expected_file

    async with open_wire([entrypoint, "stdio"], root, env, install=install) as ready:
        schemas = await catalog(ready)
        status, record = await observe(ready, "get_status", "configured_ready", {})
        status_row = canary.find_status_row(status)
        assert status_row["readiness"] == "ready" and status_row["semantic_ready"]
        assert record["provider_and_qdrant_requests"].get("qdrant", 0) > 0
        record["readiness"] = "ready"
        record["semantic_ready"] = status_row["semantic_ready"]

        scoped = {"repository": str(repo)}
        lexical, record = await observe(ready, "search_code", "lexical_effects",
                                        {**scoped, "query": "available_balance"})
        assert lexical["results"]
        assert record["provider_and_qdrant_requests"] == {}
        semantic, record = await observe(ready, "search_code", "semantic_effects",
                                         {**scoped, "query": query, "semantic": True})
        collection = canary.check_search(semantic, expected_file, profile_id)
        assert record["provider_and_qdrant_requests"].get("query_embedding", 0) > 0
        assert record["provider_and_qdrant_requests"].get("qdrant", 0) > 0
        refuse_query.set()
        try:
            refused, record = await observe(ready, "search_code", "provider_refused",
                                            {**scoped, "query": query, "semantic": True}, error=True)
        finally:
            refuse_query.clear()
        assert refused["code"] == "semantic_search_failed"
        assert refused["semantic_fallback_status"] == "failed_runtime"
        assert refused["results"] == [] and refused["semantic_profile_id"] == profile_id
        assert record["provider_and_qdrant_requests"].get("query_embedding", 0) > 0
        assert not Draft202012Validator(schemas["search_code"]).is_valid(
            {**refused, "code": "semantic_not_ready"}
        )

        [(file_id,)] = rows(database, "SELECT id FROM files WHERE relative_path = ?", (expected_file,))
        keys = rows(database, "SELECT chunk_id FROM code_chunks WHERE file_id = ?", (file_id,))
        assert keys
        with closing(sqlite3.connect(database)) as seed:
            seed.execute(
                "UPDATE chunk_summaries SET summary_text = ?, prompt_fingerprint = ? WHERE file_id = ?",
                ("Synthetic obsolete summary.", "tools-obsolete", file_id),
            )
            seed.commit()

        def derived():
            summaries = rows(database, "SELECT chunk_hash, summary_text, prompt_fingerprint "
                             "FROM chunk_summaries WHERE file_id = ? ORDER BY chunk_hash", (file_id,))
            mapping = rows(database, "SELECT chunk_id, point_id FROM semantic_points "
                           "WHERE collection = ? ORDER BY chunk_id, point_id", (collection,))
            vectors = qdrant_points(qdrant, qdrant_key, collection, sorted({pid for _, pid in mapping}))
            return summaries, mapping, sorted(vectors, key=lambda point: point["id"])

        before = derived()
        assert before[0] and all(row[2] == "tools-obsolete" for row in before[0])
        source_keys = {key for (key,) in keys}
        previous_ids = sorted({pid for key, pid in before[1] if key in source_keys})
        assert previous_ids and set(previous_ids) <= {p["id"] for p in before[2]}
        for name, outcome, args in (
            ("write_summaries", "configured_writer_refusal", scoped),
            ("summarize_sample", "configured_read_refusal", {"paths": [str(source)], "persist": False}),
            ("summarize_sample", "configured_write_refusal", {"paths": [str(source)], "persist": True}),
        ):
            refused, record = await observe(ready, name, outcome, args, error=True)
            assert refused["error"] == "Summarization not available"
            assert record["provider_and_qdrant_requests"] == {}
            assert derived() == before and published_database(root) == database
            record["derived_state_unchanged"] = True
            record["refusal"] = "summarization_unavailable"

        source.unlink()
        canary.run_quiet(
            ["git", "-c", "user.name=Tools Test", "-c", "user.email=tools@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-qam", "Remove synthetic source"],
            cwd=repo, env=env, code="fixture_commit",
        )
        rebuilt, record = await observe(ready, "reindex", "delete_source", scoped)
        assert rebuilt["mode"] == "staged_full" and rebuilt["mutation_performed"]
        replacement = published_database(root)
        assert replacement != database
        assert rows(replacement, "SELECT id FROM files WHERE relative_path = ?", (expected_file,)) == []
        for (chunk_id,) in keys:
            assert rows(replacement, "SELECT 1 FROM chunk_summaries WHERE chunk_hash = ?", (chunk_id,)) == []
            assert rows(replacement, "SELECT 1 FROM semantic_points WHERE chunk_id = ?", (chunk_id,)) == []
        new_mapping = rows(replacement, "SELECT DISTINCT collection, point_id FROM semantic_points")
        assert new_mapping
        new_collections = {new_collection for new_collection, _ in new_mapping}
        assert collection not in new_collections
        for new_collection in new_collections:
            assert qdrant_points(qdrant, qdrant_key, new_collection, previous_ids) == []
        record.update({
            "generation_replaced": True,
            "removed_summaries": len(before[0]),
            "removed_source_points_from_active_generation": len(previous_ids),
            "retained_old_generation_points": len(qdrant_points(qdrant, qdrant_key, collection, previous_ids)),
        })

        nested = repo / "nested"
        nested.mkdir()
        (nested / "synthetic.py").write_text("def scoped_fixture(value):\n    return value + 42\n")
        refuse_preflight.set()
        try:
            merged, record = await observe(
                ready, "reindex", "scoped_semantic_blocker", {**scoped, "path": str(nested)}
            )
        finally:
            refuse_preflight.clear()
        assert merged["mode"] == "merge" and merged["mutation_performed"]
        assert merged["semantic_stage"] == "blocked_preflight"
        assert merged["semantic_blocked"] > 0
        blocker = merged["semantic_blocker"]
        assert blocker["can_write_semantic_vectors"] is False and blocker["failing_checks"]
        assert record["provider_and_qdrant_requests"].get("qdrant_list_refused", 0) > 0
        assert not Draft202012Validator(schemas["reindex"]).is_valid(
            {**merged, "semantic_blocker": blocker["code"]}
        )
        record["semantic_blocker_observed"] = True

    evidence = {
        "schema": "mcp_protocol_tools_packaged_effects.v1",
        "source_revision": install["source_revision"],
        "wheel_sha256": install["wheel_sha256"],
        "protocol": era,
        "fixture": "configured_loopback_qdrant",
        "evidence_kind": "packaged_stdio",
        "injections": 0,
        "cases": observations,
    }
    evidence["projection_sha256"] = projection_digest(evidence)
    publish(Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"]) / f"tools-effects-{era}.json", evidence)
