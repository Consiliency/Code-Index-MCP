"""C2 mechanics with real SQLite rows and injected offline providers only."""

import hashlib
import json
import os
import re
import socket
import sqlite3
import time
from contextlib import closing
from functools import partial as bind
from pathlib import Path

import pytest

from mcp_server.indexing import summary_decisions
from mcp_server.indexing.decision_policy import SUMMARY_LAYOUT, Probabilities, SummaryFixture
from mcp_server.indexing.summarization import FileBatchSummarizer, _dispatch_provider
from mcp_server.setup.semantic_preflight import EnrichmentModelResolution
from mcp_server.storage.sqlite_store import SQLiteStore

TRIVIAL = [
    "def name(self): return self.name",
    "def set_age(self, age): self.age = age",
    "from api import Client as Client",
    "LIMIT = 10",
]
# Near misses which no template describes, so ordinary generation owns them.
PLAIN = [
    "def name(self): return self.name()",
    "def set_age(self, age): self.age = age + 1",
    "from api import Client as Other",
    "LIMIT = 10 + 1",
]


@pytest.fixture
def clock(monkeypatch):
    """Let a time limit pass by moving the clock, for the product and for asyncio.

    With the generous ``clock.limit``, a pause of the test process does not use it up.
    Call ``pass_limit`` on the thread of the event loop that waits for the limit.
    """
    import asyncio
    from types import SimpleNamespace

    from mcp_server.indexing import decision_policy, summarization

    late = 0

    def pass_limit():
        nonlocal late
        late += 2 * moved.limit

    def monotonic():
        return time.monotonic() + late

    moved = SimpleNamespace(limit=5, pass_limit=pass_limit, monotonic=monotonic)
    for module in (decision_policy, summarization, summary_decisions):
        monkeypatch.setattr(module, "time", moved)
    monkeypatch.setattr(asyncio.BaseEventLoop, "time", lambda _loop: monotonic())
    return moved


def _rewrite(store, args, lines):
    """Index different one-line statements under the same four chunk IDs."""
    source = "\n".join(lines) + "\n"
    Path(args["file_path"]).write_text(source)
    args["file_content"] = source
    with store._get_connection() as conn:
        conn.execute(
            "UPDATE files SET content_hash=?", (hashlib.sha256(source.encode()).hexdigest(),)
        )
        for chunk, line in zip(args["chunks"], lines, strict=True):
            chunk["content"] = line
            conn.execute(
                "UPDATE code_chunks SET content=? WHERE chunk_id=?", (line, chunk["chunk_id"])
            )


def _around_decision(monkeypatch, before=lambda: None, after=lambda: None):
    """Interleave a fault with the C2 decision step, which needs no predictor in enforce."""
    from mcp_server.indexing import summarization

    decided = []
    partition = summarization.partition

    async def observed(**kwargs):
        before()
        decided.append(await partition(**kwargs))
        after()
        return decided[-1]

    monkeypatch.setattr(summarization, "partition", observed)
    return decided


def _profile_response(generations):
    async def generate(system, prompt, **kwargs):
        ids = re.findall("^chunk_id: (.+)$", prompt, re.M)
        generations.append(ids)
        return (
            json.dumps(
                {
                    "summaries": [
                        {"chunk_id": cid, "summary": f"Generated {cid}."} for cid in reversed(ids)
                    ]
                }
            ),
            "fixture",
        )

    return generate


@pytest.fixture
def offline(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("Unexpected network or model probe")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr("mcp_server.indexing.summarization.resolve_enrichment_model", deny)
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
    for key in ("CEREBRAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "TYPESAFE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    requests, generations = [], []
    decide = summary_decisions.decide_summary

    async def shadow_only(**kwargs):
        assert os.environ["MCP_SUMMARY_DECISIONS"] == "shadow", "Enforce consulted a provider"
        return await decide(**kwargs)

    monkeypatch.setattr(summary_decisions, "decide_summary", shadow_only)

    async def predict(state):
        data = json.loads(state)
        requests.append(data)
        return {key: {"self_describing": 1.0, "cosmetic_diff": 1.0} for key in data["slots"]}

    fixture = SummaryFixture(
        SUMMARY_LAYOUT, {n: Probabilities(0.99, 0.99) for n in (1, 4)}, predict
    )
    store = SQLiteStore(str(tmp_path / "sample.db"))
    repo = store.ensure_repository_row(tmp_path)
    path = tmp_path / "sample.py"
    source = "\n".join(TRIVIAL) + "\n"
    path.write_text(source)
    file_id = store.store_file(
        repo,
        path=path,
        relative_path=path.name,
        language="python",
        size=len(source),
        content_hash=hashlib.sha256(source.encode()).hexdigest(),
    )
    chunks = []
    for i, content in enumerate(TRIVIAL, 1):
        chunk = dict(
            chunk_id=f"id-{i}", line_start=i, line_end=i, content=content, language="python"
        )
        start = source.index(content)
        store.store_chunk(
            **chunk,
            file_id=file_id,
            content_start=start,
            content_end=start + len(content),
            node_id=f"node-{i}",
            treesitter_file_id="tree",
        )
        chunks.append(chunk)
    writer = FileBatchSummarizer(
        str(store.db_path),
        None,
        summarization_config={
            "base_url": "http://127.0.0.1:9",
            "model_name": "fixture",
            "profile_id": "fixture",
        },
        decision_fixture=fixture,
    )
    monkeypatch.setattr(
        writer, "_call_profile_api", bind(_dispatch_provider, _profile_response(generations))
    )
    yield store, writer, dict(
        file_id=file_id, file_path=str(path), file_content=source, chunks=chunks
    ), requests, generations
    store.close()


@pytest.mark.parametrize("profile", [None, "fleet_local", "commercial"])
async def test_four_target_preview(offline, monkeypatch, profile):
    store, writer, args, requests, generations = offline
    if profile is None:
        monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE")
    else:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
    writer.decision_fixture = None
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    control = await writer.summarize_file_chunks(**args, persist=False)
    ids = [c["chunk_id"] for c in args["chunks"]]
    assert generations == [ids] and requests == []
    assert [s.chunk_id for s in control.summaries] == ids
    assert control.work.generation_calls == 1 and control.work.generation_targets == 4
    assert control.summaries_written == control.summaries_committed == 0

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
    generations.clear()
    result = await writer.summarize_file_chunks(**args, persist=False)
    assert not requests and not generations
    assert result.work.decision_attempts == result.work.decision_targets == 0
    assert result.work.local_targets == 4 and not result.work.fallback_reasons
    assert result.work.generation_calls == result.work.generation_targets == 0
    assert [d.chunk_id for d in result.local_descriptions] == ids
    assert result.summaries == ()
    assert (
        result.summaries_written == result.summaries_committed == result.authoritative_chunks == 0
    )
    assert result.remaining_chunks == 4 and result.missing_chunk_ids == tuple(ids)
    assert not result.scope_drained
    assert all(store.get_chunk_summary(cid) is None for cid in ids)


@pytest.fixture
def update(offline, tmp_path, monkeypatch):
    import ast
    from types import SimpleNamespace

    from mcp_server.core.path_resolver import PathResolver
    from mcp_server.core.repo_context import RepoContext
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
    from mcp_server.indexing import summarization

    _, writer, _, requests, generations = offline
    store = SQLiteStore(str(tmp_path / "update.db"), path_resolver=PathResolver(tmp_path))
    ctx = RepoContext(
        "fixture", store, tmp_path, "main", SimpleNamespace(path=tmp_path, index_generation="g1")
    )
    dispatcher = EnhancedDispatcher(
        plugins=[],
        enable_advanced_features=False,
        use_plugin_factory=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )

    def shard(path, source, root):
        return {
            "symbols": [
                {
                    "name": node.name,
                    "kind": "function",
                    "line_start": node.lineno,
                    "line_end": node.end_lineno,
                }
                for node in ast.parse(source).body
                if hasattr(node, "name")
            ]
        }

    def strict_batch(paths, **kwargs):
        # Exercise the real strict semantic input builder without constructing
        # an embedding client or writing vectors.
        from mcp_server.utils.semantic_indexer import SemanticIndexer

        indexer = object.__new__(SemanticIndexer)
        indexer.path_resolver = PathResolver(tmp_path)
        indexer.sqlite_store = store
        indexer.staging = True
        for path in paths:
            prepared = indexer._prepare_file_for_indexing(path, kwargs["expected_summary_contract"])
            assert prepared and not prepared["missing_summary_chunk_ids"]
            assert prepared["summary_snapshot"]
            for summary in prepared["summary_snapshot"].values():
                assert (
                    summary
                    and summary[1]
                    and any(summary[0] in text for text in prepared["embedding_inputs"])
                )
        assert kwargs["require_summaries"]
        assert kwargs["expected_summary_contract"] == dispatcher.get_semantic_summary_contract(ctx)
        assert dispatcher._count_missing_summaries_for_paths(ctx, paths) == 0
        return {"files_indexed": len(paths)}

    monkeypatch.setattr(dispatcher, "_build_exact_bounded_python_shard", shard)
    monkeypatch.setattr(
        dispatcher,
        "_get_semantic_indexer",
        lambda ctx: SimpleNamespace(index_files_batch=strict_batch),
    )
    monkeypatch.setattr(
        "mcp_server.setup.semantic_preflight.run_semantic_preflight",
        lambda **kw: SimpleNamespace(to_dict=lambda: {"can_write_semantic_vectors": True}),
    )
    monkeypatch.setattr(
        "mcp_server.dispatcher.dispatcher_enhanced.reload_settings",
        lambda: SimpleNamespace(
            get_semantic_default_profile=lambda: "fixture",
            semantic_preflight_timeout_seconds=5,
            get_profile_summarization_config=lambda profile: dict(writer.summarization_config),
        ),
    )
    monkeypatch.setattr(
        summarization,
        "resolve_enrichment_model",
        lambda **kw: EnrichmentModelResolution(
            "fixture", "fixture", "configured_model_served", ["fixture"], True
        ),
    )
    # The closeout constructs its own writer. Route its real dispatch through
    # the replaceable offline transport, including cancellation-resistant fakes.
    monkeypatch.setattr(writer, "_call_profile_api", _profile_response(generations))
    monkeypatch.setattr(
        summarization.ChunkWriter,
        "_call_profile_api",
        lambda self, *args, **kw: _dispatch_provider(writer._call_profile_api, *args, **kw),
    )
    original = summarization.ComprehensiveChunkWriter
    monkeypatch.setattr(
        summarization,
        "ComprehensiveChunkWriter",
        lambda **kw: original(**kw, decision_fixture=writer.decision_fixture),
    )
    yield ctx, dispatcher, requests, generations
    dispatcher.shutdown()
    store.close()


@pytest.mark.parametrize("profile", [None, "fleet_local", "commercial"])
def test_mixed_real_update_and_repeat(update, offline, monkeypatch, profile):
    ctx, dispatcher, requests, generations = update
    _, writer, *_ = offline
    if profile is None:
        monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE")
    else:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
    writer.decision_fixture = None
    store = ctx.sqlite_store

    def index(name, body, semantic=True):
        path = ctx.workspace_root / f"{name}.py"
        path.write_text(f"def {name}(self):\n    {body}\n")
        result = dispatcher.index_file(ctx, path, do_semantic=semantic)
        assert result.error is None, result
        if semantic:
            assert result.semantic["semantic_indexed"] == 1
        return result.semantic

    def retrieval():
        return [
            (store.search_bm25(name)[0]["relative_path"], store.get_symbol(name)[0]["line_start"])
            for name in ("price", "name", "total", "tax")
        ]

    index("price", "return 1+2")
    index("name", "return self.old", False)
    index("total", "return 10")
    index("tax", "return 3")
    before = retrieval()
    assert not requests and len(generations) == 3
    old_id = generations[0][0]
    prior = store.get_chunk_summary(old_id)
    assert prior["audit_metadata"]["summary_evidence"]
    generations.clear()
    mixed = [
        index("price", "return 1 + 2"),
        index("name", "return self.name"),
        index("total", "return 11"),
        index("tax", "if self.due: return 3"),
    ]
    assert retrieval() == before
    assert sum(r["summaries_committed"] for r in mixed) == 4
    assert sum(r["summary_work"]["generated_targets"] for r in mixed) == 3
    assert sum(r["summary_work"]["reused_targets"] for r in mixed) == 1
    assert all(r["summary_scope_drained"] and not r["summary_remaining_chunks"] for r in mixed)
    assert not requests and len(generations) == 3
    assert all(not r["summary_work"]["decision_attempts"] for r in mixed)
    assert store.get_chunk_summary(old_id) is None
    with store._get_connection() as conn:
        rows = conn.execute(
            "SELECT chunk_hash FROM chunk_summaries WHERE is_authoritative=1"
        ).fetchall()
        assert len(rows) == 4
        new_id = conn.execute(
            "SELECT c.chunk_id FROM code_chunks c JOIN files f ON f.id=c.file_id "
            "WHERE f.relative_path='price.py'"
        ).fetchone()[0]
    reused = store.get_chunk_summary(new_id)
    assert reused["summary_text"] == prior["summary_text"]
    assert reused["audit_metadata"]["reuse"]["predecessor_digest"]
    assert reused["prompt_fingerprint"] == prior["prompt_fingerprint"]
    generations.clear()
    cosmetic = index("price", "return 1  +  2")
    assert cosmetic["summary_work"]["reused_targets"] == 1
    assert not requests and not generations
    repeated = dispatcher.rebuild_semantic_for_paths(
        ctx, [ctx.workspace_root / f"{name}.py" for name in ("price", "name", "total", "tax")]
    )
    assert not requests and not generations and repeated["summaries_committed"] == 0


def _replace_database(db_path: str, expected_rows: int = 0) -> None:
    replacement = Path(db_path).with_suffix(".replacement")
    with closing(sqlite3.connect(db_path)) as source, closing(sqlite3.connect(replacement)) as copy:
        source.backup(copy)
        assert copy.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0] == expected_rows
    os.replace(replacement, db_path)


@pytest.mark.parametrize(
    "phase",
    [
        "unchanged",
        "admission",
        "probe",
        "decision",
        "revoked",
        "generation",
        "authority",
        "write",
        "swap_before_commit",
        "preflight",
    ],
)
def test_closeout_generation(update, offline, phase, monkeypatch):
    from mcp_server.indexing import summarization
    from mcp_server.indexing.summary_decisions import generation
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, requests, generations = update
    _, writer, *_ = offline
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x):\n    return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    admitted = generation(ctx)
    db_path = ctx.sqlite_store.db_path
    generate = writer._call_profile_api

    def revoke():
        if phase in ("revoked", "generation"):
            monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")

    def invalidate():
        if phase in ("decision", "revoked"):
            _replace_database(db_path)
        elif phase == "authority":
            ctx.registry_entry.index_generation = "g2"

    async def generate_and_replace(*args, **kwargs):
        answer = await generate(*args, **kwargs)
        _replace_database(db_path)
        return answer

    if phase == "admission":
        closeout = dispatcher.rebuild_semantic_for_paths

        def replace_before_admission(*args, **kwargs):
            assert kwargs["predecessor"].generation == admitted
            _replace_database(db_path)
            return closeout(*args, **kwargs)

        monkeypatch.setattr(dispatcher, "rebuild_semantic_for_paths", replace_before_admission)
    elif phase == "probe":
        resolve = summarization.resolve_enrichment_model

        def replace_during_resolution(**kwargs):
            _replace_database(db_path)
            return resolve(**kwargs)

        monkeypatch.setattr(summarization, "resolve_enrichment_model", replace_during_resolution)
    elif phase in ("write", "swap_before_commit"):
        persist = summarization.ChunkWriter._persist_summary

        def change_before_commit(self, **kwargs):
            stored = persist(self, **kwargs)
            if phase == "write":
                ctx.registry_entry.registration_id = "different"
            else:
                _replace_database(db_path)
            return stored

        monkeypatch.setattr(summarization.ChunkWriter, "_persist_summary", change_before_commit)
    elif phase == "preflight":
        preflight = semantic_preflight.run_semantic_preflight

        def replace_after_commit(**kwargs):
            _replace_database(db_path, expected_rows=1)
            return preflight(**kwargs)

        monkeypatch.setattr(semantic_preflight, "run_semantic_preflight", replace_after_commit)

    if phase != "unchanged":
        from types import SimpleNamespace

        monkeypatch.setattr(
            dispatcher,
            "_get_semantic_indexer",
            lambda ctx: SimpleNamespace(
                index_files_batch=lambda *a, **kw: pytest.fail("stale batch")
            ),
        )

    decided = _around_decision(monkeypatch, revoke, invalidate)
    monkeypatch.setattr(writer, "_call_profile_api", generate_and_replace)
    path.write_text("def price(x):\n    return x + 1\n")
    result = dispatcher.index_file(ctx, path)
    stats = result.semantic
    ok = phase == "unchanged"
    assert (generation(ctx) == admitted) is ok
    with closing(sqlite3.connect(db_path)) as fresh:
        rows = fresh.execute(
            "SELECT is_authoritative, audit_metadata FROM chunk_summaries"
        ).fetchall()
    committed = int(ok or phase == "preflight")
    assert len(rows) == stats["summaries_committed"] == committed
    assert stats["summaries_written"] == stats["summary_work"]["reused_targets"] == committed
    assert stats["semantic_indexed"] == int(ok) and stats["semantic_blocked"] == int(not ok)
    assert stats["summary_scope_drained"] is ok
    assert stats["summary_missing_chunks"] == stats["summary_remaining_chunks"] == 1 - committed
    assert bool(result.error) is not ok
    assert not requests and not stats["summary_work"]["decision_attempts"]
    assert len(decided) == int(phase not in ("admission", "probe"))
    assert all(len(reused) == int(phase not in ("revoked", "generation")) for _, reused in decided)
    assert (
        len(generations) == stats["summary_work"]["generation_calls"] == int(phase == "generation")
    )
    assert "cancelled" not in stats["summary_work"]["fallback_reasons"]
    if committed:
        assert rows[0][0] and json.loads(rows[0][1])["reuse"]["predecessor_digest"]


@pytest.mark.parametrize("phase", ["before", "decision", "generation", "preflight"])
def test_closeout_cancelled_coverage(update, offline, phase, monkeypatch):
    from mcp_server.indexing.summary_decisions import capture_predecessor
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, requests, generations = update
    _, writer, *_ = offline
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x):\n    return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    predecessor = capture_predecessor(ctx, path)
    assert predecessor
    path.write_text("def price(x):\n    return x + 1\n")
    assert not dispatcher.index_file(ctx, path, do_semantic=False).error
    stopped = phase == "before"
    generate = writer._call_profile_api
    preflight = semantic_preflight.run_semantic_preflight

    def revoke():
        if phase != "decision":
            monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")

    def cancel_decision():
        nonlocal stopped
        stopped = phase == "decision"

    async def generate_and_cancel(*args, **kwargs):
        nonlocal stopped
        stopped = phase == "generation"
        return await generate(*args, **kwargs)

    def cancel_preflight(**kwargs):
        nonlocal stopped
        stopped = True
        return preflight(**kwargs)

    decided = _around_decision(monkeypatch, revoke, cancel_decision)
    monkeypatch.setattr(writer, "_call_profile_api", generate_and_cancel)
    monkeypatch.setattr(semantic_preflight, "run_semantic_preflight", cancel_preflight)
    stats = dispatcher.rebuild_semantic_for_paths(
        ctx, [path], cancel_check=lambda: stopped, predecessor=predecessor
    )
    assert stats["cancelled"] and stats["semantic_stage"] == "cancelled"
    assert not stats["semantic_indexed"] and stats["semantic_blocked"] == 1
    with closing(sqlite3.connect(ctx.sqlite_store.db_path)) as fresh:
        committed = fresh.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0]
    assert (
        stats["summaries_committed"]
        == stats["summaries_written"]
        == committed
        == int(phase == "preflight")
    )
    assert stats["summary_remaining_chunks"] == stats["summary_missing_chunks"] == 1 - committed
    assert stats["summary_scope_drained"] is bool(committed)
    assert not requests and not stats["summary_work"]["decision_attempts"]
    assert len(decided) == int(phase != "before")
    assert all(bool(reused) is (phase == "decision") for _, reused in decided)
    assert (
        len(generations)
        == stats["summary_work"]["generation_calls"]
        == int(phase in ("generation", "preflight"))
    )


def test_sibling_behavior_change_invalidates_entire_context(update):
    ctx, dispatcher, requests, generations = update
    path = ctx.workspace_root / "siblings.py"
    for value in (1, 2):
        path.write_text(
            "def unchanged():\n    return 3 + 4\n\n" + f"def changed():\n    return {value}\n"
        )
        result = dispatcher.index_file(ctx, path)
        assert not result.error and result.semantic["summary_work"]["generated_targets"] == 2
    assert not requests and [len(call) for call in generations] == [2, 2]


@pytest.mark.parametrize("era", ["2025-11-25", "2026-07-28"])
async def test_preview_over_stdio(offline, monkeypatch, tmp_path, era):
    from copy import deepcopy

    from jsonschema import Draft202012Validator

    from mcp_server.cli import stdio_runner
    from mcp_server.cli.handshake import HandshakeGate
    from tests.test_mcp2_stdio_wire import MODERN_META, _connected

    store, writer, args, requests, generations = offline
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setattr(
        "mcp_server.indexing.summarization.FileBatchSummarizer", lambda **kw: writer
    )
    from mcp_server.indexing.summarization import LazyChunkWriter

    lazy = LazyChunkWriter(store.db_path, None, summarization_config=writer.summarization_config)
    for name, value in {
        "_lazy_summarizer": lazy,
        "_repo_resolver": None,
        "sqlite_store": store,
        "_gate": HandshakeGate(secret=""),
        "dispatcher": object(),
    }.items():
        monkeypatch.setattr(stdio_runner, name, value)
    discovery = era == "2026-07-28"
    meta = {"_meta": MODERN_META} if discovery else {}
    async with _connected(None if discovery else era, raw_stdio=True) as (wire, _):
        if discovery:
            assert era in (await wire.result("server/discover", meta))["supportedVersions"]
        listed = (await wire.result("tools/list", meta))["tools"]
        schemas = {t["name"]: Draft202012Validator(t["outputSchema"]) for t in listed}
        response = await wire.request(
            "tools/call",
            {**meta, "name": "summarize_sample", "arguments": {"paths": [args["file_path"]]}},
        )
    result = response["result"]
    assert not result["isError"], result
    payload = result["structuredContent"]
    assert payload == json.loads(result["content"][0]["text"])
    assert payload["model_used"] == "local_syntax" and not payload["persisted"]
    item = payload["files"][0]
    assert [d["chunk_id"] for d in item["local_descriptions"]] == [
        c["chunk_id"] for c in args["chunks"]
    ]
    assert item["summaries"] == [] and not item["scope_drained"]
    assert item["summary_work"]["summaries_committed"] == item["summaries_written"] == 0
    preview = schemas["summarize_sample"]
    preview.validate(payload)
    legacy = deepcopy(payload)
    legacy["files"][0].pop("summary_work")
    legacy["files"][0].pop("local_descriptions")
    preview.validate(legacy)
    write = schemas["write_summaries"]
    success = dict(
        chunks_summarized=0,
        limit=4,
        persisted=True,
        semantic_vectors_written=False,
        summary_chunks_attempted=4,
        summary_missing_chunks=4,
        summary_work=item["summary_work"],
    )
    write.validate(success)
    for field, invalid in (
        ("generation_calls", -1),
        ("decision_attempts", "1"),
        ("fallback_reasons", {"timeout": False}),
        ("summaries_committed", 0.5),
    ):
        malformed = deepcopy(payload)
        work = malformed["files"][0]["summary_work"]
        work[field] = invalid
        assert not preview.is_valid(malformed)
        assert not write.is_valid({**success, "summary_work": work})
    malformed = deepcopy(payload)
    malformed["files"][0]["local_descriptions"][0]["origin"] = "generated"
    assert not preview.is_valid(malformed)
    assert not requests and not generations


@pytest.mark.parametrize("case", ["local", "busy", "replaced", "stale", "fenced_after_decision"])
async def test_lazy_worker(offline, case, monkeypatch):
    import asyncio
    from contextlib import contextmanager

    from mcp_server.indexing.lock_registry import WriteGate
    from mcp_server.indexing.summarization import LazyChunkWriter

    store, batch, args, requests, generations = offline
    item = store.find_chunk_at_line(args["file_path"], 1)
    assert "metadata" in item
    if case in ("busy", "stale", "fenced_after_decision"):
        item.pop("metadata")  # Already supported non-search lazy contract.
    if case in ("busy", "fenced_after_decision"):
        _rewrite(store, args, PLAIN)
        item["content"] = PLAIN[0]
    decided = _around_decision(monkeypatch)
    if case == "stale":
        Path(args["file_path"]).write_text("secret_unindexed_change()")
    writer = LazyChunkWriter(
        store.db_path,
        None,
        summarization_config=batch.summarization_config,
        decision_fixture=batch.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    writer.BUSY_RETRY_BASE_SECONDS = 0
    busy_at = []

    @contextmanager
    def fence():
        stage = (len(decided), len(generations))
        if case == "replaced" or (case == "fenced_after_decision" and decided):
            yield WriteGate.FENCED
        elif case == "busy" and stage not in busy_at:
            busy_at.append(stage)
            yield WriteGate.BUSY
        else:
            yield WriteGate.ALLOWED

    async def generate(system, prompt):
        assert "secret_unindexed_change" not in prompt
        generations.append(1)
        return "Synthetic.", "fixture"

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, generate))
    writer.enqueue(item, write_fence=fence)
    writer.start()
    try:
        await asyncio.wait_for(writer.queue.join(), 3)
    finally:
        await writer.stop()
    assert not requests and not writer.work.decision_attempts
    assert len(decided) == int(case in ("local", "busy", "fenced_after_decision"))
    assert writer.work.fallback_reasons == (
        {"no_template": 1} if case in ("busy", "fenced_after_decision") else {}
    )
    assert len(generations) == writer.work.generation_calls == int(case in ("busy", "stale"))
    assert writer.work.local_targets == int(case == "local")
    assert writer.fenced_writes == int(case in ("replaced", "fenced_after_decision"))
    stored = store.get_chunk_summary("id-1")
    if generations:
        assert not stored["is_authoritative"] and stored["summary_text"] == "Synthetic."
    else:
        assert stored is None
    if case == "busy":
        assert busy_at == [(0, 0), (1, 0), (1, 1)] and writer.busy_writes == 3


@pytest.mark.parametrize("phase", ["queued", "decision", "generation", "retry"])
async def test_lazy_identical_replacement(offline, phase, monkeypatch):
    from contextlib import contextmanager

    from mcp_server.indexing.lock_registry import WriteGate
    from mcp_server.indexing.summarization import LazyChunkWriter

    store, batch, args, requests, generations = offline
    _rewrite(store, args, PLAIN)
    chunk = store.find_chunk_at_line(args["file_path"], 1)
    chunk.pop("metadata")
    locked = False

    @contextmanager
    def fence():
        nonlocal locked
        assert not locked
        locked = True
        try:
            yield WriteGate.BUSY if phase == "retry" and generations else WriteGate.ALLOWED
        finally:
            locked = False

    def decision():
        assert not locked
        if phase == "decision":
            _replace_database(store.db_path)

    decided = _around_decision(monkeypatch, after=decision)

    async def generate(system, prompt):
        assert not locked
        generations.append(1)
        if phase == "generation":
            _replace_database(store.db_path)
        return "Synthetic.", "fixture"

    writer = LazyChunkWriter(
        store.db_path,
        None,
        summarization_config=batch.summarization_config,
        decision_fixture=batch.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, generate))
    writer.enqueue(chunk, write_fence=fence)
    if phase == "queued":
        _replace_database(store.db_path)
    assert await writer._summarize_queued(writer.queue.get_nowait()) is None
    if phase == "retry":
        assert writer.busy_writes == 1
        _replace_database(store.db_path)
        assert await writer._summarize_queued(writer.queue.get_nowait()) is None
    assert writer.fenced_writes == 1 and writer.queue.empty()
    assert not requests and not writer.work.decision_attempts
    assert len(decided) == int(phase != "queued")
    assert len(generations) == writer.work.generation_calls == int(phase in ("generation", "retry"))
    with closing(sqlite3.connect(store.db_path)) as fresh:
        assert fresh.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0] == 0
    assert not writer.committed_writes


async def test_replacement_during_baml_input_preparation(offline, monkeypatch):
    import baml_sdk

    store, writer, args, requests, generations = offline
    writer.summarization_config.pop("base_url")
    monkeypatch.setenv("CEREBRAS_API_KEY", "offline-test")
    build = baml_sdk.ChunkInput

    def replace_before_send(**kwargs):
        if kwargs["chunk_id"] == "id-1":
            _replace_database(store.db_path)
        return build(**kwargs)

    async def deny(**kwargs):
        pytest.fail("Stale batch reached generation")

    monkeypatch.setattr(baml_sdk, "ChunkInput", replace_before_send)
    monkeypatch.setattr(baml_sdk, "SummarizeFileChunks", deny)
    result = await writer.summarize_file_chunks(**args)
    assert not requests and not generations and not result.work.generation_calls
    assert result.write_fenced and not result.summaries_committed
    assert result.remaining_chunks == 4 and not result.scope_drained


@pytest.mark.parametrize("failure", [False, True])
async def test_replacement_stops_followup_generation(offline, monkeypatch, failure):
    from mcp_server.indexing import summarization

    store, writer, args, requests, generations = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", 1)
    generate = writer._call_profile_api

    async def replace_after_first(*args, **kwargs):
        answer = await generate(*args, **kwargs)
        _replace_database(store.db_path)
        if failure:
            raise RuntimeError("Synthetic failure")
        return answer

    monkeypatch.setattr(writer, "_call_profile_api", replace_after_first)
    result = await writer.summarize_file_chunks(**args)
    assert not requests and generations == [["id-1"]]
    assert result.work.generation_calls == result.work.generation_targets == 1
    assert result.work.generated_targets == int(not failure)
    assert result.write_fenced and not result.cancelled and not result.scope_drained
    assert result.remaining_chunks == 4 and not result.summaries
    assert result.summaries_committed == result.summaries_written == writer.committed_writes == 0
    with closing(sqlite3.connect(store.db_path)) as fresh:
        assert not fresh.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0]


@pytest.mark.parametrize(
    "case",
    [
        "denied",
        "shadow",
        "uncalibrated",
        "malformed",
        "low",
        "timeout",
        "stale",
        "overlap",
        "different_content",
        "wrong_language",
        "cancel",
        "cancel_local",
        "revoked",
        "switched",
    ],
)
async def test_uncertain_decisions(offline, case, monkeypatch):
    from dataclasses import replace

    store, writer, args, requests, generations = offline
    stop = False
    if case in ("denied", "shadow", "uncalibrated", "malformed", "low", "timeout", "cancel"):
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "shadow")
    if case == "denied":
        monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "0")
    elif case == "cancel_local":

        def cancel():
            nonlocal stop
            stop = True

        _around_decision(monkeypatch, before=cancel)
        args["cancel_check"] = lambda: stop
    elif case in ("revoked", "switched"):
        mode = "off" if case == "revoked" else "shadow"
        _around_decision(
            monkeypatch, before=lambda: monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
        )
    elif case == "uncalibrated":
        writer.decision_fixture = None
    elif case == "stale":
        args["file_content"] += "# unindexed"
    elif case == "different_content":
        args["chunks"][0]["content"] = "other"
    elif case == "wrong_language":
        args["chunks"][0]["language"] = "javascript"
    elif case == "overlap":
        with store._get_connection() as conn:
            conn.execute("UPDATE code_chunks SET line_end=2 WHERE chunk_id='id-1'")
    elif case != "shadow":

        async def predict(state):
            nonlocal stop
            requests.append(state)
            if case == "cancel":
                stop = True
            if case == "timeout":
                raise TimeoutError
            if case == "malformed":
                return {}
            return {
                key: {"self_describing": 0.1, "cosmetic_diff": 1.0}
                for key in json.loads(state)["slots"]
            }

        writer.decision_fixture = replace(writer.decision_fixture, predict=predict)
        if case == "cancel":
            args["cancel_check"] = lambda: stop
    if not case.startswith("cancel"):
        writer._profile_model_resolution = EnrichmentModelResolution(
            "fixture", "fixture", "configured"
        )
    result = await writer.summarize_file_chunks(**args, persist=False)
    assert not result.local_descriptions and not result.summaries_committed
    assert (
        len(requests)
        == result.work.decision_attempts
        == int(case in ("low", "shadow", "timeout", "malformed", "cancel"))
    )
    assert len(generations) == result.work.generation_calls == int(not case.startswith("cancel"))
    assert result.cancelled is stop
    assert result.work.fallback_reasons
    reasons = {
        "denied": "denied",
        "shadow": "shadow_local",
        "uncalibrated": "missing_credential",
        "low": "low_score",
        "cancel_local": "cancelled",
        "revoked": "denied",
        "switched": "denied",
    }
    if case in reasons:
        assert result.work.fallback_reasons == {reasons[case]: 4}


@pytest.mark.parametrize("persist", [False, True])
async def test_profile_recovery_preserves_partition_and_persistence(offline, monkeypatch, persist):
    from mcp_server.indexing import summarization

    store, writer, args, requests, generations = offline
    _rewrite(store, args, TRIVIAL[:1] + PLAIN[1:])
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", 1)

    async def provider(system, prompt, **kw):
        if "chunk_id:" in prompt:
            cid = re.search("^chunk_id: (.+)$", prompt, re.M)[1]
            generations.append(cid)
            if cid == "id-3":
                raise RuntimeError("synthetic")
            return json.dumps({"summaries": [{"chunk_id": cid, "summary": "Batch."}]}), "fixture"
        assert "lines 3-3" in prompt or "lines 4-4" in prompt
        generations.append("single")
        return "Single.", "fixture"

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, provider))
    result = await writer.summarize_file_chunks(**args, persist=persist)
    assert generations == (["id-1"] if persist else []) + ["id-2", "id-3", "single", "single"]
    assert not requests and result.work.local_targets == int(not persist)
    assert result.work.generation_calls == result.work.generation_targets == len(generations)
    assert result.summaries_committed == result.summaries_written == (4 if persist else 0)
    assert result.work.generated_targets == (4 if persist else 3)
    assert writer.committed_writes == result.summaries_committed
    with store._get_connection() as conn:
        assert (
            conn.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0]
            == result.summaries_committed
        )


@pytest.mark.parametrize("case", ["off", "local", "plain", "replaced"])
async def test_search_to_worker_never_activates_a_write(offline, case, monkeypatch, tmp_path):
    import asyncio

    from mcp_server.cli.tool_handlers import handle_search_code
    from mcp_server.indexing.summarization import LazyChunkWriter
    from tests.fixtures.multi_repo import boot_test_server, build_temp_repo

    _, batch, _, requests, generations = offline
    source = f"def alpha_token(self): return self.name{'()' if case == 'plain' else ''}"
    path, repo = build_temp_repo(tmp_path, "search", seed_files={"alpha.py": source})
    fixture = batch.decision_fixture
    if case == "off":
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
        fixture = None
    with boot_test_server(tmp_path, [path]) as server:
        store = server.store_registry.get(repo)
        with store._get_connection() as conn:
            file_id = conn.execute(
                "SELECT id FROM files WHERE relative_path='alpha.py'"
            ).fetchone()[0]
        store.store_chunk(
            file_id=file_id,
            chunk_id="search",
            content=source,
            language="python",
            line_start=1,
            line_end=1,
            content_start=0,
            content_end=len(source),
            node_id="node",
            treesitter_file_id="tree",
        )
        writer = LazyChunkWriter(
            store.db_path,
            None,
            summarization_config=batch.summarization_config,
            decision_fixture=fixture,
        )
        monkeypatch.setattr(writer, "_call_profile_api", batch._call_profile_api)
        result = await handle_search_code(
            arguments={"query": "alpha_token", "repository": str(path)},
            dispatcher=server.dispatcher,
            repo_resolver=server.repo_resolver,
            sqlite_store=store,
            lazy_summarizer=writer,
        )
        assert "alpha.py" in result[0].text and writer.queue.qsize() == 1
        if case == "replaced":
            info = server.registry.get(repo)
            server.registry.begin_generation_mutation(
                repo,
                expected_registration_id=info.registration_id,
                expected_generation=info.index_generation,
            )
        writer.start()
        try:
            await asyncio.wait_for(writer.queue.join(), 3)
        finally:
            await writer.stop()
        assert not requests
        assert writer.work.fallback_reasons.get("no_template", 0) == int(case == "plain")
        assert writer.work.local_targets == int(case == "local")
        assert not generations and not writer.work.generation_calls
        assert store.get_chunk_summary("search") is None
        assert writer.fenced_writes == int(case == "replaced")


@pytest.mark.parametrize(
    "case",
    [
        "stale",
        "missing",
        "wrong_model",
        "wrong_profile",
        "edited",
        "directive",
        "import",
        "ambiguous",
        "rename",
    ],
)
def test_reuse_requires_unambiguous_proof(update, case):
    ctx, dispatcher, requests, generations = update
    path = ctx.workspace_root / "target.py"
    source = "def original(value):\n    return value+2\n"
    if case == "import":
        source = "from api import Item\n" + source
    if case == "ambiguous":
        source += "\n" + source
    path.write_text(source)
    assert not dispatcher.index_file(ctx, path).error
    if case in ("stale", "missing", "wrong_model", "wrong_profile", "edited"):
        update_field = {
            "stale": "summary_text='tampered'",
            "missing": "audit_metadata=NULL",
            "wrong_model": "llm_model='other'",
            "wrong_profile": "profile_id='other'",
            "edited": "is_authoritative=0",
        }[case]
        with ctx.sqlite_store._get_connection() as conn:
            conn.execute("UPDATE chunk_summaries SET " + update_field)
    current = source.replace("value+2", "value + 2")
    if case == "directive":
        current = "# type: ignore\n" + current
    elif case == "import":
        current = current.replace("from api", "from other")
    elif case == "rename":
        current = current.replace("original", "replacement")
    generations.clear()
    path.write_text(current)
    result = dispatcher.index_file(ctx, path)
    assert not result.error
    assert not requests
    assert len(generations) == 1 and not result.semantic["summary_work"]["reused_targets"]


def test_incremental_removal_preserves_only_operation_local_proof(update, monkeypatch):
    from mcp_server.indexing.incremental_indexer import IncrementalIndexer

    ctx, dispatcher, requests, generations = update
    path = ctx.workspace_root / "target.py"
    path.write_text("def original(x):\n    return x+2\n")
    assert not dispatcher.index_file(ctx, path).error
    store = ctx.sqlite_store
    indexer = IncrementalIndexer(store, dispatcher, ctx.workspace_root, ctx=ctx)
    repo_id = store.ensure_repository_row(ctx.workspace_root)
    monkeypatch.setattr(indexer, "_get_repository_id", lambda: repo_id)
    removed = []
    remove = store.remove_file

    def record_remove(*args):
        removed.append(remove(*args))
        return removed[-1]

    monkeypatch.setattr(store, "remove_file", record_remove)
    path.write_text("def original(x):\n    return x + 2\n")
    generations.clear()
    assert indexer._index_file(path.name) == "indexed"
    assert removed == [True] and not requests and not generations
    assert dispatcher._count_missing_summaries_for_paths(ctx, [path]) == 0


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize(("count", "sizes", "ordinary"), [(7, [4, 1, 1, 1], 0), (19, [4] * 4, 3)])
async def test_request_and_target_limits(offline, monkeypatch, mode, count, sizes, ordinary):
    store, writer, args, requests, generations = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    shadow = mode == "shadow"
    file_id = args["file_id"]
    lines = [f"FIELD_{index} = {index}" for index in range(count)]
    source = "\n".join(lines)
    with store._get_connection() as conn:
        conn.execute("DELETE FROM code_chunks")
        conn.execute(
            "UPDATE files SET content_hash=?", (hashlib.sha256(source.encode()).hexdigest(),)
        )
    chunks = []
    for i, line in enumerate(lines, 1):
        chunk = dict(chunk_id=f"c{i}", line_start=i, line_end=i, content=line, language="python")
        start = source.index(line)
        store.store_chunk(
            **chunk,
            file_id=file_id,
            content_start=start,
            content_end=start + len(line),
            node_id=f"node-{i}",
            treesitter_file_id="tree",
        )
        chunks.append(chunk)
    if ordinary or shadow:
        writer._profile_model_resolution = EnrichmentModelResolution(
            "fixture", "fixture", "configured"
        )
    result = await writer.summarize_file_chunks(
        **{**args, "chunks": chunks, "file_content": source}, persist=False
    )
    assert [len(r["slots"]) for r in requests] == (sizes if shadow else [])
    assert result.work.generation_targets == (count if shadow else ordinary)
    assert result.work.local_targets == (0 if shadow else sum(sizes))
    assert result.work.fallback_reasons.get("window_limit", 0) == ordinary
    assert bool(generations) is bool(ordinary or shadow)


async def test_concurrent_completion_is_coverage_not_a_commit(offline, monkeypatch):
    store, writer, args, requests, _ = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")

    async def concurrent(*args_, **kwargs):
        store.store_chunk_summary(
            "id-1",
            args["file_id"],
            1,
            1,
            "Concurrent.",
            "fixture",
            is_authoritative=True,
            profile_id="fixture",
            prompt_fingerprint=writer._prompt_fingerprint(),
        )
        return json.dumps({"summaries": [{"chunk_id": "id-1", "summary": "Mine."}]}), "fixture"

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, concurrent))
    result = await writer.summarize_file_chunks(**args, max_chunks=1)
    assert not requests
    assert result.work.generation_calls == result.work.generated_targets == 1
    assert result.summaries_committed == result.summaries_written == 0
    assert result.authoritative_chunks == 1 and result.remaining_chunks == 3
    assert store.get_chunk_summary("id-1")["summary_text"] == "Concurrent."


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
async def test_decision_exhausting_deadline_never_starts_generation(
    offline, monkeypatch, clock, mode
):
    import asyncio
    from dataclasses import replace

    _, writer, args, requests, generations = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    if mode == "enforce":
        _around_decision(monkeypatch, before=clock.pass_limit)

    async def slow(state):
        requests.append(state)
        clock.pass_limit()
        await asyncio.sleep(5)

    writer.decision_fixture = replace(writer.decision_fixture, predict=slow)
    result = await writer.summarize_file_chunks(
        **args, call_timeout_seconds=clock.limit, persist=False
    )
    assert result.blocked_call_reason == "timeout"
    assert len(requests) == int(mode == "shadow") and not generations
    assert not result.local_descriptions
    assert not result.summaries_committed and result.remaining_chunks == 4


@pytest.mark.parametrize("body", ["return self.compute", "self.compute = value"])
def test_template_does_not_describe_a_method_as_a_field(body):
    import ast

    params = "self" if body.startswith("return") else "self, value"
    cls = ast.parse(
        f"class A:\n    def compute(self): return 1\n    def alias({params}): {body}\n"
    ).body[0]
    assert summary_decisions._template(cls.body[1], cls, False) is None


@pytest.mark.parametrize("setter", [False, True])
@pytest.mark.parametrize(
    "name, method, attr, field",
    [
        ("Widget", "__compute", "_Widget__compute", False),
        ("Widget", "_Widget__compute", "__compute", False),
        ("_Widget", "__compute", "_Widget__compute", False),
        ("Widget", "__compute", "__compute", False),
        ("__", "__compute", "__compute", False),
        ("Widget", "__compute", "_Other__compute", True),
        ("Widget", "__compute", "__value", True),
        ("Widget", "__len__", "_Widget__len__", True),
    ],
)
def test_template_compares_mangled_names(name, method, attr, field, setter):
    import ast

    accessor = (
        f"def alias(self, value): self.{attr} = value"
        if setter
        else f"def alias(self): return self.{attr}"
    )
    cls = ast.parse(f"class {name}:\n    def {method}(self): return 1\n    {accessor}\n").body[0]
    description = summary_decisions._template(cls.body[1], cls, False)
    assert (description is not None) is field
    if field:
        assert f" {attr} field" in description


@pytest.mark.parametrize("scope", ["class Widget:", "if True:"])
@pytest.mark.parametrize("attr", ["__str__", "__repr__", "__class__", "__dict__", "__custom__"])
@pytest.mark.parametrize("accessor", ["(self): return self.{}", "(self, value): self.{} = value"])
def test_template_never_describes_a_special_attribute_as_a_field(scope, attr, accessor):
    import ast

    owner = ast.parse(f"{scope}\n    def alias{accessor.format(attr)}\n").body[0]
    parent = owner if isinstance(owner, ast.ClassDef) else None
    assert summary_decisions._template(owner.body[0], parent, False) is None


@pytest.mark.parametrize(
    "special",
    [
        ("text(self): return self.__str__", "shown(self): return self.__repr__"),
        ("kind(self, value): self.__class__ = value", "state(self, d): self.__dict__ = d"),
    ],
)
async def test_special_attributes_with_exact_evidence_generate(offline, special):
    store, writer, args, requests, generations = offline
    lines = [
        "class Widget:",
        *(f"    def {s}" for s in special),
        "    def own(self): return self.__x",
    ]
    _rewrite(store, args, lines)
    del args["chunks"][0]  # Only the header line, which is not a statement.
    with store._get_connection() as conn:
        evidence = summary_decisions.verified_evidence(
            conn, args["file_id"], args["file_path"], args["file_content"], args["chunks"]
        )
    assert list(evidence) == ["id-2", "id-3", "id-4"]
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    result = await writer.summarize_file_chunks(**args, persist=False)
    assert not requests and generations == [["id-2", "id-3"]]
    assert [d.chunk_id for d in result.local_descriptions] == ["id-4"]


async def test_near_miss_templates_generate(offline):
    store, writer, args, requests, generations = offline
    lines = [
        "def dynamic(self): return getattr(self, 'name')",
        "def run(self): return self.io()",
        "def guard(self, age): assert age; self.age = age",
        "LIMIT = 10",
    ]
    _rewrite(store, args, lines)
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    result = await writer.summarize_file_chunks(**args, persist=False)
    assert not requests and generations == [["id-1", "id-2", "id-3"]]
    assert [d.chunk_id for d in result.local_descriptions] == ["id-4"]
    assert [s.chunk_id for s in result.summaries] == generations[0]
    assert not result.summaries_committed and not result.scope_drained


async def test_large_file_recovery_only_sends_unresolved_targets(offline, monkeypatch):
    from types import SimpleNamespace

    from mcp_server.indexing import summarization

    store, writer, args, requests, generations = offline
    _rewrite(store, args, [PLAIN[0], TRIVIAL[1], PLAIN[2], TRIVIAL[3]])

    async def single(*, line_start, **kwargs):
        generations.append(line_start)
        return SimpleNamespace(summary=f"Generated line {line_start}.")

    writer.summarization_config.pop("base_url")
    monkeypatch.setenv("CEREBRAS_API_KEY", "offline-test")
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", single)
    monkeypatch.setattr(summarization, "_BATCH_FILE_SIZE_THRESHOLD", 1)
    result = await writer.summarize_file_chunks(**args, persist=False)
    assert not requests and sorted(generations) == [1, 3]
    assert [s.chunk_id for s in result.summaries] == ["id-1", "id-3"]
    assert result.work.generation_calls == result.work.generation_targets == 2
    assert result.work.fallback_reasons["large_file"] == 2
    assert not result.summaries_committed and result.remaining_chunks == 4
    with store._get_connection() as conn:
        assert not conn.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0]


async def test_rollback_preserves_calls_but_claims_no_writes(offline, monkeypatch):
    store, writer, args, requests, generations = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    persist = writer._persist_summary

    def reject_second(**kwargs):
        if kwargs["chunk_hash"] == "id-2":
            raise sqlite3.OperationalError("synthetic rollback")
        return persist(**kwargs)

    monkeypatch.setattr(writer, "_persist_summary", reject_second)
    result = await writer.summarize_file_chunks(**args)
    assert not requests and len(generations) == result.work.generation_calls == 1
    assert result.work.generated_targets == 4
    assert result.blocked_call_reason == "storage_error" and result.remaining_chunks == 4
    assert result.summaries_committed == writer.committed_writes == result.summaries_written == 0
    assert all(store.get_chunk_summary(chunk["chunk_id"]) is None for chunk in args["chunks"])


async def test_partial_scope_does_not_retry_missing_ids(offline, monkeypatch):
    from mcp_server.indexing.summarization import ComprehensiveChunkWriter

    store, base, _, requests, generations = offline
    writer = ComprehensiveChunkWriter(
        str(store.db_path),
        None,
        summarization_config=base.summarization_config,
        decision_fixture=base.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")

    async def partial(*args, **kwargs):
        generations.append(1)
        return json.dumps({"summaries": [{"chunk_id": "id-1", "summary": "Only one."}]}), "fixture"

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, partial))
    result = await writer.process_scope(max_batches=1)
    assert result.blocked_call_reason == "incomplete_attempt"
    assert not requests and len(generations) == result.work.generation_calls == 1
    assert result.work.generation_targets == 4
    assert (
        result.summaries_committed == result.summaries_written == result.work.generated_targets == 1
    )
    assert (
        result.remaining_chunks == len(result.missing_chunk_ids) == 3 and not result.scope_drained
    )


def _batch_payload(monkeypatch, writer, calls, unusable, on_batch=lambda ids: None):
    """Answer listed batches with ``unusable`` entries, other batches and single chunks fully."""

    async def generate(system, prompt, **kwargs):
        ids = re.findall("^chunk_id: (.+)$", prompt, re.M)
        calls.append(ids or int(re.search(r"\(lines (\d+)-", prompt)[1]))
        if not ids:
            return "Single.", "fixture"
        on_batch(ids)
        entries = [{"chunk_id": cid, "summary": "Batch."} for cid in ids]
        return json.dumps({"summaries": unusable if ids[-1] == "id-4" else entries}), "fixture"

    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, generate))


@pytest.mark.parametrize("window", [4, 2])
@pytest.mark.parametrize(
    "unusable",
    [
        [None],
        [],
        ["text", 1, {}],
        [{"chunk_id": "id-3"}, {"chunk_id": 4, "summary": "Text."}],
        [{"chunk_id": "id-3", "summary": " "}, {"chunk_id": "id-4", "summary": ""}],
        [{"chunk_id": "other", "summary": "Text."}],
        [{"chunk_id": "id-4", "summary": "One."}, {"chunk_id": "id-4", "summary": "Two."}],
    ],
)
async def test_batch_without_a_usable_summary_recovers(offline, monkeypatch, unusable, window):
    from mcp_server.indexing import summarization

    _, writer, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", window)
    _batch_payload(monkeypatch, writer, calls, unusable)
    result = await writer.summarize_file_chunks(**args)
    ids = ["id-1", "id-2", "id-3", "id-4"]
    # A window which already succeeded is never sent again.
    done = 0 if window == 4 else 2
    assert calls == [ids[i : i + window] for i in range(0, 4, window)] + [1, 2, 3, 4][done:]
    assert [s.origin for s in result.summaries] == (
        ["profile_batch"] * done + ["profile_single"] * (4 - done)
    )
    assert result.summaries_committed == 4 and result.scope_drained
    assert result.work.generation_calls == len(calls)


@pytest.mark.parametrize("limit, singles", [("cancel", []), ("deadline", []), ("chunks", [1])])
async def test_unusable_batch_recovery_keeps_its_limits(offline, monkeypatch, limit, singles):
    from mcp_server.indexing import summarization

    _, writer, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    stopped = []

    def on_batch(ids):
        if limit == "cancel":
            stopped.append(1)
        if limit == "deadline":
            time.sleep(0.6)

    if limit == "chunks":
        monkeypatch.setattr(summarization, "_DOC_TOPOLOGICAL_RECOVERY_CHUNK_LIMIT", 1)
        args["chunks"] = [{**chunk, "language": "markdown"} for chunk in args["chunks"]]
    _batch_payload(monkeypatch, writer, calls, [None], on_batch)
    result = await writer.summarize_file_chunks(
        **args,
        call_timeout_seconds=0.5 if limit == "deadline" else None,
        cancel_check=lambda: bool(stopped),
    )
    assert calls == [["id-1", "id-2", "id-3", "id-4"], *singles]
    assert result.summaries_committed == len(singles)
    assert result.cancelled is (limit == "cancel")
    assert (result.blocked_call_reason == "timeout") is (limit == "deadline")


@pytest.mark.parametrize(
    "failure, origin, expected_calls",
    [
        ("connection", "sampling", 1),
        ("429", "sampling", 1),
        ("503", "sampling", 2),
        ("malformed", "profile_single", 5),
        ("blank", "profile_single", 5),
        ("batch_500", "profile_single", 5),
        ("batch_timeout", "profile_single", 5),
        ("429_other_key", "direct", 5),
        ("429_other_model", "direct", 5),
    ],
)
async def test_profile_outage_is_scoped_to_one_file_call(
    offline, monkeypatch, failure, origin, expected_calls
):
    from types import SimpleNamespace

    import httpx
    import openai

    _, writer, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delattr(writer, "_call_profile_api")
    local = failure.startswith("batch_")
    if local:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    url = "http://127.0.0.1:9/v1" if local else "https://api.openai.com/v1"
    model = "chat" if local else "gpt-5.4-nano"
    writer.summarization_config.update(base_url=url + "/", model_name=model)
    if failure == "429_other_key":
        monkeypatch.setenv("PROFILE_KEY", "offline-profile")
        writer.summarization_config["api_key_env"] = "PROFILE_KEY"
    if failure == "429_other_model":
        writer.summarization_config["openai_model"] = "other"
    writer._profile_model_resolution = EnrichmentModelResolution(model, model, "configured")
    request = httpx.Request("POST", url + "/chat/completions")

    class Client:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=self)
            self.profile = "base_url" in kwargs

        async def create(self, **kwargs):
            calls.append(kwargs)
            if failure == "connection":
                raise openai.APIConnectionError(request=request)
            if failure == "batch_timeout" and len(calls) == 1:
                raise openai.APITimeoutError(request=request)
            if (
                failure.isdigit()
                or (failure.startswith("429_") and self.profile)
                or (failure == "batch_500" and len(calls) == 1)
            ):
                status = 500 if local else int(failure[:3])
                response = httpx.Response(status, request=request)
                raise openai.APIStatusError("offline", response=response, body=None)
            text = "Single." if len(calls) > 1 else (" " if failure == "blank" else "bad json")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

        async def close(self):
            pass

    async def sample(**kwargs):
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model="sample")

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    writer.session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
        create_message=sample,
    )
    for _ in range(2):
        calls.clear()
        result = await writer.summarize_file_chunks(**args, persist=False)
        extra = int(failure == "503")
        assert len(calls) == expected_calls
        assert [s.origin for s in result.summaries] == [origin] * 4
        assert result.work.generation_calls == 5 + extra
        assert result.work.generation_targets == 8 + extra
        limit = "max_tokens" if local else "max_completion_tokens"
        assert calls[0][limit] == 600
        assert all(
            call.keys() & {"max_tokens", "max_completion_tokens"} == {limit} for call in calls
        )


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("case", ["sample", "concurrent", "mixed"])
async def test_recovery_origin(offline, monkeypatch, mode, persist, case):
    from types import SimpleNamespace

    from mcp_server.indexing import summarization

    store, writer, args, requests, calls = offline
    _rewrite(store, args, PLAIN)
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", 1)
    writer._profile_model_resolution = EnrichmentModelResolution(
        "fixture", "fixture", "configured", ["fixture"], True
    )
    args["chunks"] = args["chunks"][: 4 if case == "mixed" else 1]

    async def sample(**kwargs):
        calls.append("sampling")
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model="sampling-model")

    writer.session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
        create_message=sample,
    )
    writes = []
    original = SQLiteStore.store_chunk_summary

    def record(self, *pos, **kw):
        writes.append(kw["chunk_hash"])
        return original(self, *pos, **kw)

    monkeypatch.setattr(SQLiteStore, "store_chunk_summary", record)

    async def profile(system, prompt, **kwargs):
        if "chunk_id:" not in prompt:
            calls.append("single")
            if case == "sample" or calls.count("single") > 1:
                raise RuntimeError("offline")
            return "Single.", "single-model"
        cid = re.search("^chunk_id: (.+)$", prompt, re.M)[1]
        calls.append(cid)
        if case == "mixed" and cid == "id-1":
            return json.dumps({"summaries": [{"chunk_id": cid, "summary": "Batch."}]}), "fixture"
        if case != "sample":
            line = int(cid[-1])
            original(
                store,
                cid,
                args["file_id"],
                line,
                line,
                "Concurrent.",
                "other",
                is_authoritative=True,
                profile_id="fixture",
                provider_name="competitor",
                prompt_fingerprint=writer._prompt_fingerprint(),
                audit_metadata={"owner": "other"},
            )
            with store._get_connection() as conn:
                conn.execute(
                    "INSERT INTO semantic_points(profile_id, chunk_id, point_id, collection) "
                    "VALUES ('fixture', ?, 42, 'fixture')",
                    (cid,),
                )
        raise RuntimeError("batch unavailable")

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, profile))
    result = await writer.summarize_file_chunks(**args, persist=persist)
    expected = {
        "sample": [("id-1", "mcp_sampling", "sampling-model")],
        "concurrent": [],
        "mixed": [
            ("id-1", "openai_compatible", "fixture"),
            ("id-3", "openai_compatible", "single-model"),
            ("id-4", "mcp_sampling", "sampling-model"),
        ],
    }[case]
    assert (
        calls
        == {
            "sample": ["id-1", "single", "sampling"],
            "concurrent": ["id-1"],
            "mixed": ["id-1", "id-2", "single", "single", "sampling"],
        }[case]
    )
    assert not requests
    assert result.work.fallback_reasons.get("no_template", 0) == (
        len(args["chunks"]) if mode == "enforce" and not persist else 0
    )
    assert result.work.generation_calls == result.work.generation_targets == len(calls)
    assert result.work.generated_targets == len(expected)
    assert writes == ([cid for cid, _, _ in expected] if persist else [])
    assert result.summaries_committed == result.summaries_written == len(writes)
    assert result.authoritative_chunks == len(writes) + int(case != "sample")
    assert result.remaining_chunks == len(args["chunks"]) - result.authoritative_chunks
    assert result.scope_drained == (result.remaining_chunks == 0)
    with closing(sqlite3.connect(store.db_path)) as reader:
        assert reader.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0] == (
            result.authoritative_chunks
        )
        assert reader.execute("SELECT point_id FROM semantic_points").fetchall() == (
            [] if case == "sample" else [(42,)]
        )
        assert reader.execute("SELECT count(*) FROM pending_vector_deletions").fetchone() == (0,)
        if case != "sample":
            assert reader.execute(
                "SELECT summary_text, audit_metadata FROM chunk_summaries WHERE llm_model='other'"
            ).fetchone() == ("Concurrent.", json.dumps({"owner": "other"}))
        for cid, provider, model in expected if persist else ():
            row = reader.execute(
                "SELECT llm_model, provider_name, audit_metadata, profile_id, prompt_fingerprint "
                "FROM chunk_summaries WHERE chunk_hash=?",
                (cid,),
            ).fetchone()
            assert row[:2] == (model, provider)
            audit = json.loads(row[2])
            assert (audit["llm_model"], audit["provider_name"]) == row[:2]
            assert row[3:] == ("fixture", writer._prompt_fingerprint())
            assert (audit["profile_id"], audit["prompt_fingerprint"]) == row[3:]
            assert (
                audit["origin"]
                == {
                    "sampling-model": "sampling",
                    "fixture": "profile_batch",
                    "single-model": "profile_single",
                }[model]
            )
            if provider == "mcp_sampling":
                assert not audit.get("base_url") and "effective_model_name" not in audit
                assert "summary_evidence" not in audit
    assert [(s.chunk_id, s.provider_name, s.llm_model) for s in result.summaries] == expected


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        (("actual",), "actual"),
        (("actual", "actual"), "actual"),
        (("actual", "other"), None),
        (("actual", None), None),
    ],
)
async def test_preview_models_across_files(offline, tmp_path, monkeypatch, models, expected):
    from types import SimpleNamespace

    from mcp_server.cli.tool_handlers import handle_summarize_sample

    store, writer, args, _, calls = offline
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    paths = [args["file_path"]]
    if len(models) > 1:
        other = tmp_path / "second.py"
        other.write_text("value = 2\n")
        paths.append(str(other))
        file_id = store.store_file(
            store.ensure_repository_row(tmp_path),
            path=other,
            relative_path=other.name,
            language="python",
            size=other.stat().st_size,
            content_hash="hash",
        )
        store.store_chunk(
            file_id=file_id,
            chunk_id="second",
            line_start=1,
            line_end=1,
            content="value = 2",
            language="python",
            node_id="second",
            treesitter_file_id="tree",
            content_start=0,
            content_end=9,
        )

    async def provider(system, prompt, **kwargs):
        if "chunk_id:" not in prompt:
            calls.append("single")
            raise RuntimeError("offline")
        calls.append("batch")
        if "second" in prompt and not models[-1]:
            raise RuntimeError("offline")
        ids = re.findall("^chunk_id: (.+)$", prompt, re.M)
        return json.dumps({"summaries": [{"chunk_id": cid, "summary": "OK."} for cid in ids]}), (
            models[-1] if "second" in prompt else models[0]
        )

    async def sample(**kwargs):
        calls.append("sample")
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model=None)

    writer.session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
        create_message=sample,
    )
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, provider))
    monkeypatch.setattr(
        "mcp_server.indexing.summarization.FileBatchSummarizer", lambda **kw: writer
    )
    response = await handle_summarize_sample(
        arguments={"paths": paths},
        dispatcher=object(),
        repo_resolver=None,
        sqlite_store=store,
        lazy_summarizer=writer,
    )
    payload = json.loads(response[0].text)
    assert payload["model_used"] == expected
    assert calls.count("batch") == len(models)
    assert calls[len(models) :] == ["single", "sample"] * models.count(None)
    assert payload["total_chunks"] == 3 + len(models)
    for file in payload["files"]:
        assert file["summary_work"]["summaries_committed"] == 0
        assert all(set(item) == {"symbol", "lines", "summary"} for item in file["summaries"])


@pytest.mark.parametrize("stage", ["prior", "batch", "recovery", "audit"])
async def test_probe_budget(offline, monkeypatch, clock, stage):
    import asyncio
    import threading
    from types import SimpleNamespace

    from mcp_server.indexing import summarization
    from mcp_server.indexing.summary_decisions import Predecessor

    store, writer, args, requests, calls = offline
    probes = []
    released, done = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def slow_probe(**kwargs):
        probes.append(kwargs["timeout_s"])
        loop.call_soon_threadsafe(clock.pass_limit)
        try:
            released.wait(10)
            return EnrichmentModelResolution("fixture", "late-model", "configured")
        finally:
            done.set()

    async def batch(*pos, **kwargs):
        if stage == "audit":
            return [SimpleNamespace(chunk_id="id-1", summary="Already generated.")]
        raise RuntimeError("offline")

    monkeypatch.setattr(summarization, "resolve_enrichment_model", slow_probe)
    if stage == "prior":
        writer.predecessor = Predecessor("generation", args["file_path"], ())
    else:
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    if stage in {"audit", "recovery"}:
        monkeypatch.setattr(writer, "_call_profile_batch_api", batch)
    try:
        result = await writer.summarize_file_chunks(
            **args, max_chunks=1, call_timeout_seconds=clock.limit
        )
        # It came back without waiting for the probe.
        assert not requests and not calls and not done.is_set()
        if stage == "audit":
            assert not probes and result.summaries_committed == 1
            return
        assert len(probes) == 1 and 0 < probes[0] <= clock.limit
        assert result.blocked_call_reason == "timeout"
        assert result.work.generation_calls == result.summaries_committed == 0
    finally:
        released.set()
    assert await asyncio.to_thread(done.wait, 1)
    await asyncio.sleep(0)
    assert writer._profile_model_resolution is None
    assert not calls and not requests and store.get_chunk_summary("id-1") is None


async def test_probe_capacity_and_late_cancellation(offline, monkeypatch):
    import asyncio
    import threading

    from mcp_server.indexing import summarization

    store, writer, args, requests, calls = offline
    started = []
    release = threading.Event()

    def probe(**kwargs):
        started.append(threading.get_ident())
        release.wait(2)
        return EnrichmentModelResolution("fixture", "stale-model", "configured")

    def submit():
        return writer.summarize_file_chunks(**args, max_chunks=1, call_timeout_seconds=1)

    monkeypatch.setattr(summarization, "resolve_enrichment_model", probe)
    owners = [asyncio.create_task(submit()) for _ in range(summarization._PROBE_WORKERS)]
    try:
        async with asyncio.timeout(1):
            while len(started) < len(owners):
                await asyncio.sleep(0.002)
        for owner in owners:
            owner.cancel()
        assert all(
            isinstance(item, asyncio.CancelledError)
            for item in (await asyncio.gather(*owners, return_exceptions=True))
        )
        for _ in range(3):
            refused = await submit()
            assert refused.blocked_call_reason == "probe_busy"
            assert refused.work.generation_calls == refused.summaries_committed == 0
        assert len(set(started)) == len(started) == 2
        assert not calls and not requests
        # A permitted cached profile remains independently usable while probes drain.
        current = EnrichmentModelResolution("fixture", "fixture", "configured")
        writer._profile_model_resolution = current
        assert (await submit()).summaries_committed == 1
    finally:
        release.set()
    # Barrier on both workers proves cancelled jobs have relinquished their slots.
    barrier = threading.Barrier(2)
    await asyncio.gather(
        *(asyncio.wrap_future(summarization._PROBE_POOL.submit(barrier.wait, 1)) for _ in owners)
    )
    assert len(started) == 2 and writer._profile_model_resolution is current
    assert calls == [["id-1"]]
    assert store.get_chunk_summary("id-1")["llm_model"] == "fixture"


async def test_expiry_during_transaction_rolls_back_all_rows(offline, monkeypatch, clock):
    store, writer, args, _, calls = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    persist = writer._persist_summary
    writes = []

    def delayed(**fields):
        writes.append(fields["chunk_hash"])
        result = persist(**fields)
        clock.pass_limit()
        return result

    monkeypatch.setattr(writer, "_persist_summary", delayed)
    result = await writer.summarize_file_chunks(**args, call_timeout_seconds=clock.limit)
    assert writes == ["id-1"] and len(calls) == 1
    assert result.blocked_call_reason == "timeout"
    assert result.summaries_committed == result.summaries_written == 0
    assert result.work.generated_targets == result.remaining_chunks == 4
    assert all(store.get_chunk_summary(c["chunk_id"]) is None for c in args["chunks"])


@pytest.mark.parametrize("running_loop", [False, True])
def test_closeout_drains_stopped_decision(
    update, offline, monkeypatch, running_loop, caplog, record_property
):
    import asyncio
    import threading
    import time
    from dataclasses import replace

    from mcp_server.dispatcher import dispatcher_enhanced
    from mcp_server.indexing import decision_policy

    ctx, dispatcher, requests, generations = update
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "shadow")
    _, writer, *_ = offline
    path = ctx.workspace_root / "price.py"
    path.write_text("def price(x):\n    return x+1\n")
    assert not dispatcher.index_file(ctx, path).error
    generations.clear()
    release, drained = threading.Event(), threading.Event()
    loops, durations = [], []
    run = dispatcher_enhanced._run_coro_blocking
    summarize = FileBatchSummarizer.summarize_file_chunks

    async def timed(self, **kwargs):
        return await summarize(self, **{**kwargs, "call_timeout_seconds": 0.03})

    def measured(coro):
        start = time.monotonic()
        result = run(coro)
        durations.append(time.monotonic() - start)
        return result

    async def resistant(state):
        requests.append(state)
        loops.append(asyncio.get_running_loop())
        end = time.monotonic() + 0.2
        try:
            while not release.is_set() and time.monotonic() < end:
                try:
                    await asyncio.sleep(0.002)
                except asyncio.CancelledError:
                    pass
            raise RuntimeError("late failure")
        finally:
            drained.set()

    async def index_inside_loop():
        return dispatcher.index_file(ctx, path)

    monkeypatch.setattr(FileBatchSummarizer, "summarize_file_chunks", timed)
    monkeypatch.setattr(dispatcher_enhanced, "_run_coro_blocking", measured)
    writer.decision_fixture = replace(writer.decision_fixture, predict=resistant)
    path.write_text("def price(x):\n    return x + 1\n")
    try:
        result = (
            asyncio.run(index_inside_loop()) if running_loop else dispatcher.index_file(ctx, path)
        )
        stats = result.semantic
        assert stats["semantic_stage"] == "blocked_summary_call_timeout", stats
        assert stats["summaries_committed"] == 0 and not stats["summary_scope_drained"]
        assert stats["summary_work"]["decision_attempts"] == len(requests) == 1
        assert stats["summary_work"]["generation_calls"] == len(generations) == 0
        assert len(durations) == 1
        record_property("elapsed_ms", round(durations[0] * 1000, 2))
        assert durations[0] < 0.14, durations
        assert not drained.is_set() and not loops[0].is_closed()
    finally:
        release.set()
    assert drained.wait(1)
    until = time.monotonic() + 1
    while not loops[0].is_closed() and time.monotonic() < until:
        time.sleep(0.002)
    assert loops[0].is_closed()
    assert not any(task.get_loop() is loops[0] for task in decision_policy._pending)
    assert "Task was destroyed" not in caplog.text and "never retrieved" not in caplog.text
    assert dispatcher._count_missing_summaries_for_paths(ctx, [path]) == 1
    assert not generations
    retry = dispatcher.rebuild_semantic_for_paths(ctx, [path])
    assert retry["summaries_committed"] == retry["semantic_indexed"] == len(generations) == 1


def test_closeout_capacity_and_late_generation(update, offline, monkeypatch, clock, caplog):
    import asyncio
    import threading

    from mcp_server.dispatcher.dispatcher_enhanced import _run_coro_blocking
    from mcp_server.indexing import summarization

    ctx, dispatcher, _, _ = update
    store, writer, args, _, calls = offline
    path = ctx.workspace_root / "capacity.py"
    path.write_text("def capacity(x): return x + 2\n")
    assert not dispatcher.index_file(ctx, path, do_semantic=False).error
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    release = threading.Event()
    loops, cancelled, completed = [], [], []
    generate = writer._call_profile_api

    async def resistant(*pos, **kwargs):
        calls.append("batch")
        loops.append(asyncio.get_running_loop())
        clock.pass_limit()
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(True)
            async with asyncio.timeout(60):
                while not release.is_set():
                    await asyncio.sleep(0.002)
        completed.append(True)
        raise RuntimeError("late failure must not trigger recovery")

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, resistant))
    try:
        for _ in range(2):
            outcome = _run_coro_blocking(
                writer.summarize_file_chunks(**args, max_chunks=1, call_timeout_seconds=clock.limit)
            )
            assert outcome.blocked_call_reason == "timeout" and not outcome.summaries_committed
            assert outcome.work.generation_calls == 1
        for _ in range(3):
            blocked = dispatcher.rebuild_semantic_for_paths(ctx, [path])
            assert blocked["semantic_stage"] == "blocked_summary_generation"
            assert "busy" in blocked["semantic_error"]
            assert blocked["summary_missing_chunks"] == 1 and not blocked["summary_scope_drained"]
            assert (
                blocked["summary_work"]["generation_calls"] == blocked["summaries_committed"] == 0
            )
        assert len(loops) == 2 and all(not loop.is_closed() for loop in loops)
        assert not completed and len(cancelled) == 2
    finally:
        release.set()
    until = time.monotonic() + 1
    while not all(loop.is_closed() for loop in loops) and time.monotonic() < until:
        time.sleep(0.002)
    assert all(loop.is_closed() for loop in loops)
    assert len(completed) == 2 and calls == ["batch", "batch"]
    assert not summarization._STOPPED_GENERATIONS
    assert "Task was destroyed" not in caplog.text and "never retrieved" not in caplog.text
    assert store.get_chunk_summary("id-1") is None
    monkeypatch.setattr(writer, "_call_profile_api", generate)
    retry = dispatcher.rebuild_semantic_for_paths(ctx, [path])
    assert retry["summaries_committed"] == retry["semantic_indexed"] == 1


def test_blocking_wait_keeps_writer_until_rollback(offline, monkeypatch, clock):
    import threading
    from contextlib import contextmanager

    from mcp_server.dispatcher.dispatcher_enhanced import _run_coro_blocking

    store, writer, args, _, _ = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    persist = writer._persist_summary
    inside, release, returned = threading.Event(), threading.Event(), threading.Event()
    fenced = threading.Event()
    results = []

    @contextmanager
    def fence():
        fenced.set()
        try:
            yield True
        finally:
            fenced.clear()

    def paused(**fields):
        stored = persist(**fields)
        clock.pass_limit()
        inside.set()
        assert release.wait(10)
        return stored

    def owner():
        results.append(
            _run_coro_blocking(
                writer.summarize_file_chunks(**args, max_chunks=1, call_timeout_seconds=clock.limit)
            )
        )
        returned.set()

    monkeypatch.setattr(writer, "_persist_summary", paused)
    writer.write_fence = fence
    thread = threading.Thread(target=owner)
    thread.start()
    try:
        assert inside.wait(clock.limit)
        assert not returned.wait(0.08)
        assert fenced.is_set() and thread.is_alive()
    finally:
        release.set()
        thread.join(2)
    assert returned.is_set() and not fenced.is_set()
    assert results[0].blocked_call_reason == "timeout" and not results[0].summaries_committed
    assert store.get_chunk_summary("id-1") is None


async def test_cancelled_generation_never_resumes_recovery(offline, monkeypatch):
    import asyncio

    from mcp_server.indexing import summarization

    store, writer, args, _, calls = offline
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", 1)

    async def resistant(*pos, **kwargs):
        calls.append("batch")
        if len(calls) == 1:
            return json.dumps({"summaries": [{"chunk_id": "id-1", "summary": "OK."}]}), "fixture"
        entered.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            done.set()
        raise RuntimeError("late error")

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, resistant))
    owner = asyncio.create_task(writer.summarize_file_chunks(**args, call_timeout_seconds=1))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        assert not done.is_set()
    finally:
        release.set()
    await asyncio.wait_for(done.wait(), 1)
    await asyncio.sleep(0)
    assert calls == ["batch", "batch"]
    assert all(store.get_chunk_summary(c["chunk_id"]) is None for c in args["chunks"])
    assert not summarization._STOPPED_GENERATIONS


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("running_loop", [False, True])
@pytest.mark.parametrize("outcome", ["cancel", "answer", "error", "replace"])
def test_single_path_stage_stop(
    update, offline, monkeypatch, mode, running_loop, outcome, record_property
):
    import asyncio
    import threading
    import time

    from mcp_server.dispatcher import dispatcher_enhanced

    ctx, dispatcher, _, calls = update
    _, writer, *_ = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    path = ctx.workspace_root / "single.py"
    path.write_text("def single(x): return x + 2\n")
    assert not dispatcher.index_file(ctx, path, do_semantic=False).error
    timing = {}
    run = dispatcher_enhanced._run_coro_blocking

    def stage_budget(*args, **kwargs):
        if args == (60, 60):
            timing["start"] = time.monotonic()
            return 0.03
        return max(*args, **kwargs)

    def measure_stage(coro):
        try:
            return run(coro)
        finally:
            timing["returned"] = time.monotonic()

    # Hold the clock until the provider starts, so a slow host cannot spend the
    # 30 ms budget or the closeout limit on setup. It then runs in real time, or
    # after 5 s regardless.
    real_clock = time.monotonic
    begun = real_clock()
    resume = begun + 5

    def stage_clock():
        return begun + max(0.0, real_clock() - resume)

    monkeypatch.setattr(time, "monotonic", stage_clock)
    if outcome != "replace":
        # Reduce only the actual dispatcher stage timer, leaving file budgets intact.
        monkeypatch.setattr(dispatcher_enhanced, "max", stage_budget, raising=False)
        monkeypatch.setattr(dispatcher_enhanced, "_run_coro_blocking", measure_stage)
    settled = threading.Event()
    closed = threading.Event()

    async def provider(system, prompt, **kwargs):
        nonlocal resume
        resume = min(resume, real_clock())
        calls.append(prompt)
        if "chunk_id:" not in prompt:
            return "Late fallback.", "fixture"
        cid = re.search("^chunk_id: (.+)$", prompt, re.M)[1]
        try:
            if outcome == "replace":
                _replace_database(ctx.sqlite_store.db_path)
            else:
                try:
                    await asyncio.sleep(2)
                except asyncio.CancelledError:
                    if outcome == "cancel":
                        raise
                    # Outlive the closeout. Waiting for this cleanup would time out.
                    for _ in range(200):
                        if closed.is_set():
                            break
                        await asyncio.sleep(0.005)
                    if outcome == "error":
                        raise RuntimeError("late error")
            return json.dumps({"summaries": [{"chunk_id": cid, "summary": "Late."}]}), "fixture"
        finally:
            settled.set()

    async def inside_loop():
        return dispatcher.rebuild_semantic_for_paths(ctx, [path])

    monkeypatch.setattr(writer, "_call_profile_api", provider)
    start = time.monotonic()
    stats = (
        asyncio.run(inside_loop())
        if running_loop
        else dispatcher.rebuild_semantic_for_paths(ctx, [path])
    )
    elapsed = time.monotonic() - start
    if outcome != "replace":
        stage = timing["returned"] - timing["start"]
        record_property("stage_ms", round(stage * 1000, 2))
        record_property("dispatcher_ms", round(elapsed * 1000, 2))
        assert stage >= 0.03
    if outcome in ("answer", "error"):
        assert not settled.is_set(), "closeout waited for provider cleanup"
    closed.set()
    assert settled.wait(1)
    with closing(sqlite3.connect(ctx.sqlite_store.db_path)) as reader:
        rows = reader.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0]
    assert rows == stats["summaries_committed"] == stats["semantic_indexed"] == 0, stats
    assert len(calls) == stats["summary_work"]["generation_calls"] == 1
    assert stats["summary_chunks_attempted"] == 1
    assert stats["summary_missing_chunks"] == stats["summary_remaining_chunks"] == 1
    assert not stats["summary_scope_drained"] and stats["semantic_blocked"] == 1
    assert stats["summary_call_timed_out"] is (outcome != "replace")
    # Well below the provider's 2 s call and 1 s cleanup, which nothing may wait for,
    # and far enough above the 30 ms stage for a busy host to be scheduled.
    assert elapsed < 0.9


@pytest.mark.parametrize("mode", ["off", "enforce"])
async def test_unset_file_timeout_still_revokes_generation(offline, monkeypatch, mode):
    import asyncio

    store, writer, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_repo_scope_call_timeout_seconds", lambda: 0.03)
    settled = asyncio.Event()

    async def resistant(*args, **kwargs):
        calls.append("batch")
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            await asyncio.sleep(0.02)
            settled.set()
            raise RuntimeError("late failure") from None

    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, resistant))
    result = await writer.summarize_file_chunks(**args)
    await asyncio.wait_for(settled.wait(), 1)
    assert result.blocked_call_reason == "timeout"
    assert result.work.generation_calls == len(calls) == 1
    assert not result.summaries_committed and not store.get_chunk_summary("id-1")


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("busy", [False, True])
async def test_lazy_stop_owns_delayed_provider(offline, monkeypatch, mode, busy):
    import asyncio
    from contextlib import contextmanager

    from mcp_server.indexing.lock_registry import WriteGate
    from mcp_server.indexing.summarization import LazyChunkWriter

    store, base, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    _rewrite(store, args, PLAIN)
    item = store.find_chunk_at_line(args["file_path"], 1)
    item.pop("metadata")
    started = asyncio.Event()
    closing_writer = False

    @contextmanager
    def fence():
        yield WriteGate.BUSY if busy and closing_writer else WriteGate.ALLOWED

    async def provider(*args, **kwargs):
        calls.append("send")
        if len(calls) == 1:
            started.set()
            try:
                await asyncio.sleep(3)
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
        return "Generated.", "fixture"

    writer = LazyChunkWriter(
        store.db_path,
        None,
        summarization_config=base.summarization_config,
        decision_fixture=base.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, provider))
    writer.enqueue(item, fence)
    writer.enqueue(item, fence)
    writer.start()
    worker = writer._task
    await asyncio.wait_for(started.wait(), 1)
    closing_writer = True
    stop = asyncio.create_task(writer.stop())
    await asyncio.sleep(0)
    writer.start()
    writer.enqueue(item, fence)
    done, _ = await asyncio.wait({stop}, timeout=0.3)
    if not done:
        worker.cancel()
        await stop
        await writer.stop()
    with closing(sqlite3.connect(store.db_path)) as reader:
        assert reader.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0] == 0
    assert done and worker.done() and writer._task is None and writer._in_flight is None
    assert writer.queue.empty() and not writer.busy_writes and not writer.committed_writes
    await asyncio.wait_for(writer.queue.join(), 0.2)
    assert calls == ["send"]
    closing_writer = False
    writer.start()
    try:
        writer.enqueue(item, fence)
        await asyncio.wait_for(writer.queue.join(), 1)
        assert writer.committed_writes == 1 and len(calls) == 2
    finally:
        await writer.stop()


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("late_error", [False, True])
async def test_lazy_shutdown_during_stalled_generation(offline, monkeypatch, mode, late_error):
    import asyncio

    from mcp_server.indexing import summarization

    store, base, args, requests, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    _rewrite(store, args, PLAIN)
    started, caught, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    refused = asyncio.Event()

    async def retry():
        calls.append("unauthorized retry")

    async def provider(*args, **kwargs):
        calls.append("send")
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            caught.set()
            await release.wait()
            # Exercise the original request's dispatch check after restart.
            try:
                await _dispatch_provider(retry)
            except summarization._SendStopped:
                refused.set()
            if late_error:
                raise RuntimeError("late failure") from None
            return "Late.", "fixture"
        return "Fresh.", "fixture"

    writer = summarization.LazyChunkWriter(
        store.db_path,
        None,
        summarization_config=base.summarization_config,
        decision_fixture=base.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, provider))
    first, second = (store.find_chunk_at_line(args["file_path"], i) for i in (1, 2))
    for item in (first, second):
        item.pop("metadata")
        writer.enqueue(item)
    writer.start()
    worker = writer._task
    try:
        await asyncio.wait_for(started.wait(), 1)
        stop = asyncio.create_task(writer.stop())
        join = asyncio.create_task(writer.queue.join())
        await asyncio.wait_for(caught.wait(), 1)
        _, pending = await asyncio.wait({stop, join}, timeout=0.5)
        assert not pending
        await stop
        assert worker.cancelled() and writer._task is writer._in_flight is None
        assert writer.queue.empty() and writer._sqlite_store is None
        assert calls == ["send"] and writer.work.generation_calls == 1
        assert not requests and not writer.work.decision_attempts
        assert writer.work.fallback_reasons.get("no_template", 0) == int(mode == "enforce")
        assert writer.work.generated_targets == writer.committed_writes == 0
        (child,) = summarization._LAZY_GENERATIONS
        assert not child.done()

        writer.start()
        before = writer.work.to_dict()
        release.set()
        await asyncio.wait_for(refused.wait(), 1)
        done, _ = await asyncio.wait({child}, timeout=1)
        assert done and not summarization._LAZY_GENERATIONS
        assert calls == ["send"] and writer.work.to_dict() == before
        assert writer.committed_writes == writer.busy_writes == writer.fenced_writes == 0
        assert writer._sqlite_store is None and writer.queue.empty()
        assert all(store.get_chunk_summary(item["chunk_hash"]) is None for item in (first, second))

        writer.enqueue(second)
        await asyncio.wait_for(writer.queue.join(), 1)
        assert calls == ["send", "send"] and writer.committed_writes == 1
        assert store.get_chunk_summary(second["chunk_hash"])["summary_text"] == "Fresh."
    finally:
        release.set()
        await writer.stop()


async def test_lazy_generation_capacity_survives_restart(offline, monkeypatch, caplog):
    import asyncio

    from mcp_server.indexing import summarization

    store, base, args, requests, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    item = store.find_chunk_at_line(args["file_path"], 1)
    item.pop("metadata")
    started, release = asyncio.Event(), asyncio.Event()

    async def stalled(*args, **kwargs):
        calls.append("send")
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
            # Unlike ordinary endpoint errors, probe timeouts propagate out of generation.
            raise summarization._ProbeTimeout from None
        return "Fresh.", "fixture"

    writer = summarization.LazyChunkWriter(
        store.db_path,
        None,
        summarization_config=base.summarization_config,
        decision_fixture=base.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, stalled))
    limit = summarization._MAX_LAZY_GENERATIONS
    try:
        for _ in range(limit):
            started.clear()
            writer.start()
            writer.enqueue(item)
            await asyncio.wait_for(started.wait(), 1)
            stop = asyncio.create_task(writer.stop())
            done, _ = await asyncio.wait({stop}, timeout=0.5)
            assert done
            await stop
            await asyncio.wait_for(writer.queue.join(), 1)
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "enforce")
        writer.start()
        for _ in range(3):
            writer.enqueue(item)
        await asyncio.wait_for(writer.queue.join(), 1)
        assert not requests
        assert writer.work.fallback_reasons == {"lazy_generation_busy": 3}
        assert len(calls) == writer.work.generation_calls == limit
        assert len(summarization._LAZY_GENERATIONS) == limit
        release.set()
        finished, pending = await asyncio.wait(set(summarization._LAZY_GENERATIONS), timeout=1)
        assert not pending and not summarization._LAZY_GENERATIONS
        del finished
        assert not writer.committed_writes and store.get_chunk_summary("id-1") is None
        monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
        writer.enqueue(item)
        await asyncio.wait_for(writer.queue.join(), 1)
        assert len(calls) == limit + 1 and writer.committed_writes == 1
        assert "never retrieved" not in caplog.text
    finally:
        release.set()
        await writer.stop()


async def test_lazy_stop_keeps_storage_until_worker_cleanup(offline, monkeypatch):
    import asyncio

    from mcp_server.indexing.summarization import LazyChunkWriter

    store, _, args, *_ = offline
    writer = LazyChunkWriter(store.db_path, None)
    item = store.find_chunk_at_line(args["file_path"], 1)
    item.pop("metadata")
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    storage = writer._get_sqlite_store()
    order = []
    close = storage.close

    def record_close():
        order.append("close")
        close()

    async def summarize(**kwargs):
        entered.set()
        try:
            await release.wait()
        finally:
            cleaning.set()
            await release.wait()
            order.append("cleanup")

    monkeypatch.setattr(storage, "close", record_close)
    monkeypatch.setattr(writer, "summarize_chunk", summarize)
    writer.enqueue(item)
    writer.start()
    await asyncio.wait_for(entered.wait(), 1)
    stops = [asyncio.create_task(writer.stop()) for _ in range(2)]
    try:
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not any(stop.done() for stop in stops)
        assert writer._sqlite_store is storage and not order
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*stops), 1)
    await asyncio.wait_for(writer.queue.join(), 1)
    assert order == ["cleanup", "close"] and writer._sqlite_store is None


@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize("action", ["clean", "replace", "stop", "delay"])
async def test_profile_dispatch_after_constructor(offline, monkeypatch, mode, action):
    from types import SimpleNamespace

    import openai

    from mcp_server.indexing import summarization

    store, base, args, _, calls = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    writer = FileBatchSummarizer(
        store.db_path, None, summarization_config=base.summarization_config
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    stopped = False
    closed = []
    late = 0
    # Move the clock instead of waiting, or a pause of the test process uses up the limit.
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + late)
    monkeypatch.setattr(summarization, "time", clock)

    class Client:
        def __init__(self, **kwargs):
            nonlocal stopped, late
            self.chat = SimpleNamespace(completions=self)
            if action == "replace":
                _replace_database(store.db_path)
            elif action == "stop":
                stopped = True
            elif action == "delay":
                late = 10

        async def create(self, **kwargs):
            calls.append(kwargs["model"])
            answer = json.dumps({"summaries": [{"chunk_id": "id-1", "summary": "Clean."}]})
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=answer))]
            )

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    result = await writer.summarize_file_chunks(
        **args, max_chunks=1, call_timeout_seconds=5, cancel_check=lambda: stopped
    )
    assert closed == [True]
    assert (
        len(calls)
        == result.work.generation_calls
        == result.work.generation_targets
        == int(action == "clean")
    )
    assert result.summaries_committed == int(action == "clean")
    assert result.write_fenced is (action == "replace")
    assert result.cancelled is (action == "stop")
    assert (result.blocked_call_reason == "timeout") is (action == "delay")
    with closing(sqlite3.connect(store.db_path)) as reader:
        assert reader.execute("SELECT count(*) FROM chunk_summaries").fetchone()[0] == int(
            action == "clean"
        )


@pytest.mark.parametrize("cause", ["cancel", "revoked"])
@pytest.mark.parametrize("endpoint", ["OPENAI", "CEREBRAS", "ANTHROPIC"])
async def test_direct_provider_stopped_during_construction(offline, monkeypatch, endpoint, cause):
    from types import SimpleNamespace

    import httpx
    import openai

    from mcp_server.indexing.summarization import ChunkWriter, _call_tally

    store, _, _, _, calls = offline
    for key in ("OPENAI", "CEREBRAS", "ANTHROPIC"):
        monkeypatch.delenv(f"{key}_API_KEY", raising=False)
    monkeypatch.setenv(f"{endpoint}_API_KEY", "offline")
    stopped = False

    class Client:
        def __init__(self, **kwargs):
            nonlocal stopped
            if cause == "cancel":
                stopped = True
            else:
                monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS")
            self.chat = SimpleNamespace(completions=self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            await self.close()

        async def close(self):
            calls.append("closed")

        async def create(self, *args, **kwargs):
            pytest.fail("provider dispatched after stop")

        post = create

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    writer = ChunkWriter(store.db_path, None)
    with _call_tally() as tally:
        assert await writer._call_direct_api("system", "prompt", cancel_check=lambda: stopped) == (
            None,
            None,
        )
    assert calls == ["closed"]
    assert tally.work.generation_calls == tally.work.generation_targets == 0


@pytest.mark.parametrize("route", ["ordinary", "task"])
@pytest.mark.parametrize("mode", ["off", "enforce"])
@pytest.mark.parametrize(
    "case,limit,pass_size,expected",
    [
        ("sampling", 1, 1, ["sampling-model"]),
        ("mixed", 2, 2, [None]),
        ("mixed", 3, 1, ["sampling-model", None, None]),
        ("unknown", 2, 1, [None, None]),
        ("competitor", 2, 2, ["sampling-model", "sampling-model"]),
    ],
)
async def test_write_model_over_stdio(
    offline, monkeypatch, route, mode, case, limit, pass_size, expected
):
    from types import SimpleNamespace

    from mcp_server.cli import stdio_runner, task_write_summaries, tool_handlers
    from mcp_server.cli.handshake import HandshakeGate
    from mcp_server.indexing import summarization
    from mcp_server.storage.mcp_task_registry import MCPTaskRegistry
    from tests.test_mcp2_stdio_wire import _connected

    store, base, args, _, calls = offline
    registry = MCPTaskRegistry()
    progress = []
    record = registry.record_progress
    original = summarization.ComprehensiveChunkWriter.__init__

    async def observe(*pos, **kwargs):
        if "model_used" in kwargs["progress"]:
            progress.append(kwargs["progress"].copy())
        return await record(*pos, **kwargs)

    async def sample(**kwargs):
        calls.append("sample")
        model = None if case == "unknown" and calls.count("sample") == 1 else "sampling-model"
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model=model)

    async def profile(system, prompt, **kwargs):
        match = re.search("^chunk_id: (.+)$", prompt, re.M)
        if match is None:
            calls.append("single")
            raise RuntimeError("offline")
        cid = match[1]
        calls.append(cid)
        if case == "mixed" and cid == ("id-1" if pass_size == 2 else "id-2"):
            return json.dumps({"summaries": [{"chunk_id": cid, "summary": "Batch."}]}), "fixture"
        if case == "competitor" and cid == "id-1":
            store.store_chunk_summary(
                "id-2",
                args["file_id"],
                2,
                2,
                "Other.",
                "competing-model",
                is_authoritative=True,
                profile_id="fixture",
                provider_name="competitor",
                prompt_fingerprint=base._prompt_fingerprint(),
            )
        raise RuntimeError("offline")

    def initialize(self, **kwargs):
        kwargs["session"] = SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
            create_message=sample,
        )
        original(self, **kwargs, decision_fixture=base.decision_fixture)
        self._profile_model_resolution = EnrichmentModelResolution(
            "fixture", "fixture", "configured"
        )
        self._call_profile_api = bind(_dispatch_provider, profile)

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    monkeypatch.setattr(summarization, "_PROFILE_BATCH_CHUNK_COUNT", 1)
    monkeypatch.setattr(summarization.ComprehensiveChunkWriter, "__init__", initialize)
    monkeypatch.setattr(registry, "record_progress", observe)
    monkeypatch.setattr(
        task_write_summaries.Settings, "get_semantic_default_profile", lambda self: "fixture"
    )
    monkeypatch.setattr(
        task_write_summaries.Settings,
        "get_profile_summarization_config",
        lambda self, profile: dict(base.summarization_config),
    )
    for module in (task_write_summaries, tool_handlers):
        monkeypatch.setattr(module, "SUMMARY_PASS_LIMIT", pass_size)
    for name, value in {
        "_repo_resolver": None,
        "sqlite_store": store,
        "_gate": HandshakeGate(secret=""),
        "dispatcher": object(),
        "_task_registry": registry,
        "_lazy_summarizer": SimpleNamespace(
            can_summarize=lambda: True, update_session=lambda _: None
        ),
    }.items():
        monkeypatch.setattr(stdio_runner, name, value)
    async with _connected(registry=registry, raw_stdio=True) as (wire, _):
        params = {"name": "write_summaries", "arguments": {"limit": limit}}
        if route == "task":
            admission = await wire.result("tools/call", {**params, "task": {}})
            task_id = admission["task"]["taskId"]
            reply = await wire.result("tasks/result", {"taskId": task_id})
            assert reply["_meta"]["io.modelcontextprotocol/related-task"]["taskId"] == task_id
        else:
            reply = await wire.result("tools/call", params)
    assert not reply["isError"], reply
    payload = reply["structuredContent"]
    assert payload == json.loads(reply["content"][0]["text"])
    with closing(sqlite3.connect(store.db_path)) as reader:
        rows = reader.execute(
            "SELECT llm_model, provider_name FROM chunk_summaries ORDER BY chunk_hash"
        ).fetchall()
    sampled = ("sampling-model", "mcp_sampling")
    assert (
        rows
        == {
            "sampling": [sampled],
            "mixed": (
                [("fixture", "openai_compatible"), sampled]
                if pass_size == 2
                else [sampled, ("fixture", "openai_compatible"), sampled]
            ),
            "unknown": [("unknown", "mcp_sampling"), sampled],
            "competitor": [sampled, ("competing-model", "competitor"), sampled],
        }[case]
    )
    own = len(rows) - int(case == "competitor")
    assert payload["chunks_summarized"] == own
    assert payload["summary_work"]["generation_calls"] == len(calls)
    assert payload["model_used"] == expected[-1]
    if route == "task":
        assert [item["model_used"] for item in progress] == expected
        assert progress[-1]["chunks_summarized"] == own


@pytest.mark.parametrize("mode", ["off", "enforce"])
def test_stage_deadline_expires_during_semantic_preflight(update, monkeypatch, mode):
    import time

    from mcp_server.dispatcher import dispatcher_enhanced
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, _, calls = update
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    path = ctx.workspace_root / "preflight.py"
    path.write_text("def preflight(x): return x + 2\n")
    assert not dispatcher.index_file(ctx, path).error
    calls.clear()
    original = semantic_preflight.run_semantic_preflight

    def slow_preflight(**kwargs):
        time.sleep(0.055)
        return original(**kwargs)

    monkeypatch.setattr(semantic_preflight, "run_semantic_preflight", slow_preflight)
    monkeypatch.setattr(
        dispatcher_enhanced,
        "max",
        lambda *a, **kw: 0.03 if a == (60, 60) else max(*a, **kw),
        raising=False,
    )
    stats = dispatcher.rebuild_semantic_for_paths(ctx, [path])
    assert stats["summary_call_timed_out"] and stats["summary_scope_drained"]
    assert stats["summary_remaining_chunks"] == stats["summary_missing_chunks"] == 0
    assert not calls and not stats["semantic_indexed"] and stats["semantic_blocked"] == 1


@pytest.mark.parametrize("surface", ["file", "chunk"])
@pytest.mark.parametrize("revoke", ["before", "during_probe", "during_constructor", None])
async def test_commercial_profile_needs_egress_permission(offline, monkeypatch, surface, revoke):
    """The bundled commercial profile obeys the same policy as every direct provider."""
    from types import SimpleNamespace

    import openai
    import yaml

    from mcp_server.indexing import summarization

    store, base, args, _, calls = offline
    bundled = yaml.safe_load(Path("code-index-mcp.profiles.yaml").read_text())
    config = bundled["profiles"]["commercial_high"]["summarization"]
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    events = []

    def stop(stage):
        events.append(stage)
        if stage == revoke:
            monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")

    def resolve(**kwargs):
        stop("during_probe")
        model = kwargs["configured_model"]
        return EnrichmentModelResolution(model, model, "configured", [model], True)

    class Client:
        def __init__(self, **kwargs):
            stop("during_constructor")
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **kwargs):
            events.append("send")
            text = "Synthetic."
            if surface == "file":
                text = json.dumps(
                    {"summaries": [{"chunk_id": c["chunk_id"], "summary": text} for c in chunks]}
                )
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

        async def close(self):
            pass

    chunks = args["chunks"]
    monkeypatch.setattr(summarization, "resolve_enrichment_model", resolve)
    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    writer = FileBatchSummarizer(
        store.db_path, None, summarization_config={**config, "profile_id": "commercial_high"}
    )
    stop("before")
    assert writer.can_summarize() is (revoke != "before")
    if surface == "file":
        result = await writer.summarize_file_chunks(**args)
        assert result.summaries_committed == (0 if revoke else 4)
        assert (result.blocked_call_reason == "deployment_policy") is (revoke == "before")
        assert result.work.generation_calls == int(not revoke)
    else:
        text = await writer.summarize_chunk("id-1", args["file_id"], 1, 1, "name", TRIVIAL[0])
        assert text == (None if revoke else "Synthetic.")
    assert (
        events
        == {
            "before": ["before"],
            "during_probe": ["before", "during_probe"],
            "during_constructor": ["before", "during_probe", "during_constructor"],
            None: ["before", "during_probe", "during_constructor", "send"],
        }[revoke]
    )


@pytest.fixture
def cerebras(offline, monkeypatch):
    """One real file call whose profile, BAML and raw routes all reach Cerebras."""
    from types import SimpleNamespace

    import httpx
    import openai
    from baml_bridge import BamlError

    from baml_sdk.ai.errors import classify_http_sync

    store, writer, args, _, _ = offline
    monkeypatch.delattr(writer, "_call_profile_api")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setenv("CEREBRAS_API_KEY", "offline-cerebras")
    url = "https://api.cerebras.ai/v1"
    writer.summarization_config.update(
        base_url=url, model_name="gpt-oss-120b", api_key_env="CEREBRAS_API_KEY"
    )
    writer._profile_model_resolution = EnrichmentModelResolution(
        "gpt-oss-120b", "gpt-oss-120b", "configured"
    )
    calls, failures = [], {}

    def raise_for(route):
        calls.append(route)
        return failures.get(route)

    class Client:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=self)

        async def create(self, **kwargs):
            route = "raw" if kwargs["model"] == "llama3.1-8b" else "profile"
            failure = raise_for(route)
            request = httpx.Request("POST", url + "/chat/completions")
            if failure == "connection":
                raise openai.APIConnectionError(request=request)
            if failure:
                response = httpx.Response(failure, request=request)
                raise openai.APIStatusError("offline", response=response, body=None)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Raw."))]
            )

        async def close(self):
            pass

    def baml(route):
        async def send(**kwargs):
            if failure := raise_for(route):
                import baml_sdk

                raise BamlError(
                    baml_sdk.ai.errors.NetworkFailure(provider="openai", detail="offline")
                    if failure == "connection"
                    else classify_http_sync("openai", failure, "{}")
                )
            return SimpleNamespace(summary="BAML.")

        return send

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", baml("baml"))
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", baml("baml_batch"))

    async def sample(**kwargs):
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model="sampled")

    writer.session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
        create_message=sample,
    )
    return writer, args, calls, failures


@pytest.mark.parametrize(
    "failures, change, expected, origin",
    [
        ({"profile": "connection"}, None, ["profile"], "sampling"),
        ({"profile": 503}, None, ["profile"] * 2, "sampling"),
        ({"profile": 429}, None, ["profile"] + ["raw"] * 4, "direct"),
        ({"profile": 429}, "alias", ["profile"] + ["raw"] * 4, "direct"),
        ({"profile": 429}, "key", ["profile"] + ["baml"] * 4, "baml_single"),
        ({"profile": 429}, "model", ["profile"] + ["baml"] * 4, "baml_single"),
        ({"profile": 429, "baml": 429}, "model", ["profile", "baml"] + ["raw"] * 4, "direct"),
        ({"profile": "connection"}, "url", ["profile"], "sampling"),
        ({"profile": "connection"}, "other_host", ["profile"] + ["baml"] * 4, "baml_single"),
        ({"baml_batch": "connection"}, "none", ["baml_batch"], "sampling"),
        ({"baml_batch": 429}, "none", ["baml_batch"] + ["raw"] * 4, "direct"),
        ({"baml_batch": 503}, "none", ["baml_batch"] + ["baml"] * 4, "baml_single"),
        (
            {"baml_batch": 503, "baml": 429, "raw": "connection"},
            "none",
            ["baml_batch", "baml", "raw"],
            "sampling",
        ),
    ],
)
async def test_failed_transport_is_skipped_by_every_route(
    cerebras, monkeypatch, failures, change, expected, origin
):
    writer, args, calls, fail = cerebras
    fail.update(failures)
    config = writer.summarization_config
    if change in ("alias", "key"):
        config["api_key_env"] = "PROFILE_KEY"
        monkeypatch.setenv("PROFILE_KEY", "offline-cerebras" if change == "alias" else "separate")
    elif change == "model":
        writer._profile_model_resolution = EnrichmentModelResolution("m", "m", "configured")
    elif change == "url":
        config["base_url"] = "https://API.cerebras.ai:443/v1/"
    elif change == "other_host":
        config["base_url"] = "http://127.0.0.1:9/v1"
    elif change == "none":
        del config["base_url"]
    for _ in range(2):  # Suppression ends with the operation.
        calls.clear()
        result = await writer.summarize_file_chunks(**args, persist=False)
        assert calls == expected
        assert [s.origin for s in result.summaries] == [origin] * 4
        assert "offline-cerebras" not in repr(result)


@pytest.fixture
def keyed(offline, monkeypatch):
    """Profile and direct routes with one endpoint and model, so only the sent key differs."""
    from types import SimpleNamespace

    import httpx
    import openai

    _, writer, _, _, _ = offline
    monkeypatch.delattr(writer, "_call_profile_api")
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    url = "http://127.0.0.1:9/v1"
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    writer.summarization_config.update(
        base_url=url, model_name="m", openai_model="m", api_key_env="PROFILE_KEY"
    )
    writer._profile_model_resolution = EnrichmentModelResolution("m", "m", "configured")
    sent, limited, rotate = [], set(), {}

    class Client:
        def __init__(self, *, api_key, **kwargs):
            self.chat = SimpleNamespace(completions=self)
            self.send = ("profile" if "base_url" in kwargs else "direct", api_key)

        async def create(self, **kwargs):
            sent.append(self.send)
            for name, value in rotate.pop(self.send, {}).items():
                monkeypatch.setenv(name, value)
            if self.send[1] in limited:
                response = httpx.Response(429, request=httpx.Request("POST", url))
                raise openai.APIStatusError("offline", response=response, body=None)
            text = SimpleNamespace(content="Single.")
            return SimpleNamespace(choices=[SimpleNamespace(message=text)])

        async def close(self):
            pass

    async def sample(**kwargs):
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model="sampled")

    monkeypatch.setattr(openai, "AsyncOpenAI", Client)
    writer.session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
        create_message=sample,
    )
    return writer, sent, limited, rotate


A, B, C = "synthetic-a", "synthetic-b", "synthetic-c"


@pytest.mark.parametrize(
    "keys, limited, rotate, expected, origins",
    [
        # The profile key rotates while its limited request is in flight.
        (
            (A, A),
            {A},
            {("profile", A): {"PROFILE_KEY": B}},
            [("profile", A)] + [("profile", B)] * 4,
            ["profile_single"] * 4,
        ),
        (
            (A, A),
            {A, B},
            {("profile", A): {"PROFILE_KEY": B}},
            [("profile", A), ("profile", B)],
            ["sampling"] * 4,
        ),
        # The direct key rotates, and the limited value moves to the profile.
        (
            (C, A),
            {A, C},
            {("direct", A): {"OPENAI_API_KEY": B, "PROFILE_KEY": A}},
            [("profile", C), ("direct", A)] + [("direct", B)] * 3,
            ["sampling"] + ["direct"] * 3,
        ),
        # The keys trade places, so each name now holds the other route's value.
        (
            (A, B),
            {A},
            {("profile", A): {"PROFILE_KEY": B, "OPENAI_API_KEY": A}},
            [("profile", A)] + [("profile", B)] * 4,
            ["profile_single"] * 4,
        ),
        # A missing or empty profile key is sent as the local default.
        ((None, "vllm-local"), {"vllm-local"}, {}, [("profile", "vllm-local")], ["sampling"] * 4),
        (("", "vllm-local"), {"vllm-local"}, {}, [("profile", "vllm-local")], ["sampling"] * 4),
        (
            (None, A),
            {"vllm-local"},
            {},
            [("profile", "vllm-local")] + [("direct", A)] * 4,
            ["direct"] * 4,
        ),
    ],
)
async def test_rate_limit_follows_the_credential_which_was_sent(
    offline, keyed, monkeypatch, caplog, keys, limited, rotate, expected, origins
):
    from contextlib import contextmanager

    from mcp_server.indexing import summarization

    writer, sent, limits, rotations = keyed
    tallies = []
    call_tally = summarization._call_tally

    @contextmanager
    def observed():
        with call_tally() as tally:
            tallies.append(tally)
            yield tally

    monkeypatch.setattr(summarization, "_call_tally", observed)
    limits.update(limited)
    for _ in range(2):  # Suppression ends with the operation.
        for name, value in zip(("PROFILE_KEY", "OPENAI_API_KEY"), keys, strict=True):
            monkeypatch.delenv(name, raising=False)
            if value is not None:
                monkeypatch.setenv(name, value)
        sent.clear()
        rotations.update(rotate)
        result = await writer.summarize_file_chunks(**offline[2], persist=False)
        assert sent == expected
        assert [s.origin for s in result.summaries] == origins
        assert result.work.generation_calls == len(sent) + origins.count("sampling")
        for text in (repr(result), json.dumps(result.to_dict()), repr(tallies), caplog.text):
            assert not re.search("synthetic-|vllm-local", text)
    # The same key has an unrelated identity in the next operation.
    first, second = (tally.outages for tally in tallies)
    assert first and len(first) == len(second) and not first & second


async def test_key_which_becomes_limited_during_the_probe_is_not_sent(keyed, monkeypatch):
    from mcp_server.indexing import summarization

    writer, sent, limited, _ = keyed
    limited.add(A)
    monkeypatch.setenv("PROFILE_KEY", A)
    monkeypatch.setenv("OPENAI_API_KEY", C)

    def rotate_back(**kwargs):
        monkeypatch.setenv("PROFILE_KEY", A)
        return EnrichmentModelResolution("m", "m", "configured")

    monkeypatch.setattr(summarization, "resolve_enrichment_model", rotate_back)
    with summarization._call_tally() as tally:
        assert await writer._call_direct_api("system", "prompt") == ("Single.", None)
        writer._profile_model_resolution = None
        monkeypatch.setenv("PROFILE_KEY", B)
        assert await writer._call_direct_api("system", "prompt") == ("Single.", None)
        assert tally.work.generation_calls == 3
    assert sent == [("profile", A), ("direct", C), ("direct", C)]


async def _rotate_during_baml(offline, monkeypatch, function, restored, send, keys):
    """Rotate the key just after one BAML call starts, then check what was sent and skipped."""
    import asyncio

    import baml_sdk

    _, writer, args, _, _ = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    monkeypatch.setenv("CEREBRAS_API_KEY", A)
    writer.summarization_config.pop("base_url")
    started = []

    async def rotated(**kwargs):
        call = asyncio.ensure_future(send(**kwargs))
        await asyncio.sleep(0)
        if not started:
            monkeypatch.setenv("CEREBRAS_API_KEY", B)
        started.append(1)
        try:
            return await call
        finally:
            if restored:
                monkeypatch.setenv("CEREBRAS_API_KEY", A)

    async def unavailable(*args):
        raise RuntimeError("offline")

    monkeypatch.setattr(baml_sdk, function, rotated)
    monkeypatch.setattr(writer, "_call_cerebras_api", unavailable)
    if function == "SummarizeChunkAlone":
        # Leave the first BAML send to the single-chunk route.
        monkeypatch.setattr(writer, "_call_batch_api", unavailable)
    result = await writer.summarize_file_chunks(**args, persist=False)
    # One limited single-chunk call has already used up its own chunk.
    served = 0 if restored else 4 if function == "SummarizeFileChunks" else 3
    assert keys == [A] + [B] * served
    assert [s.origin for s in result.summaries] == ["baml_single"] * served
    assert not [name for name in os.environ if name.startswith("MCP_BAML_KEY_")]


BAML_ROTATIONS = pytest.mark.parametrize(
    "function, restored",
    [(f, r) for f in ("SummarizeFileChunks", "SummarizeChunkAlone") for r in (False, True)],
)


@BAML_ROTATIONS
async def test_baml_rate_limit_follows_the_credential_which_was_sent(
    offline, monkeypatch, function, restored
):
    import asyncio
    from types import SimpleNamespace

    from baml_bridge import BamlError

    import baml_sdk
    from baml_sdk.ai.errors import classify_http_sync

    keys = []

    async def send(client=None, **kwargs):
        # Like the native client, read the key's variable only after the call has started.
        await asyncio.sleep(0.01)
        keys.append(os.environ[client.api_key.name if client else "CEREBRAS_API_KEY"])
        if keys[-1] == A:
            raise BamlError(classify_http_sync("openai", 429, "{}"))
        return SimpleNamespace(summary="BAML.")

    # Neither generated function can reach the network, whatever the test does.
    monkeypatch.setattr(baml_sdk, "SummarizeFileChunks", send)
    monkeypatch.setattr(baml_sdk, "SummarizeChunkAlone", send)
    await _rotate_during_baml(offline, monkeypatch, function, restored, send, keys)


@pytest.fixture
def isolated_cerebras(monkeypatch):
    """A loopback endpoint for the native client, only where the OS has no other network.

    Rust ignores Python's socket guard, and an ignored client override would reach
    the hosted API. Run with ``unshare -rn sh -c 'ip link set lo up; pytest ...'``.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from mcp_server.indexing import summarization

    if [name for _, name in socket.if_nameindex()] != ["lo"]:
        pytest.skip("the native BAML client needs a loopback-only network namespace")
    keys = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            keys.append(self.headers["authorization"].removeprefix("Bearer "))
            summary = json.dumps({"chunk_id": "name", "summary": "BAML."})
            message = {"role": "assistant", "content": summary}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            body = json.dumps({"id": "x", "model": "m", "choices": [choice]}).encode()
            self.send_response(429 if keys[-1] == A else 200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    monkeypatch.setattr(summarization, "_CEREBRAS_URL", f"http://127.0.0.1:{server.server_port}/v1")
    yield keys
    server.shutdown()
    thread.join()
    server.server_close()


@BAML_ROTATIONS
async def test_native_baml_sends_the_key_its_rate_limit_names(
    offline, isolated_cerebras, monkeypatch, function, restored
):
    import baml_sdk

    send = getattr(baml_sdk, function)
    await _rotate_during_baml(offline, monkeypatch, function, restored, send, isolated_cerebras)


async def test_pinned_baml_client_matches_the_generated_client(monkeypatch):
    """Build requests only. Nothing here sends one."""
    from baml_sdk import SummarizeChunkAlone_spec, SummarizeFileChunks_spec
    from mcp_server.indexing.summarization import _cerebras_client

    monkeypatch.setenv("CEREBRAS_API_KEY", A)
    file = dict(language="python", file_path="a.py", file_content="x = 1", chunks=[])
    chunk = dict(language="python", symbol="x", line_start=1, line_end=1, content="x = 1")
    chunk.update(parent_context="", file_context="")
    specs = (await SummarizeFileChunks_spec(**file), await SummarizeChunkAlone_spec(**chunk))
    with pytest.raises(RuntimeError, match="offline"):
        async with _cerebras_client(A) as client:
            assert await client.api_key.get() == A
            assert A not in repr(client)  # BAML can record this value.
            for spec in specs:
                generated = await spec.build_request()
                pinned = await spec.build_request(client=client)
                assert generated.url == pinned.url and generated.method == pinned.method
                assert generated.headers == pinned.headers
                assert generated.timeout == pinned.timeout
                assert json.loads(generated.body) == json.loads(pinned.body)
            raise RuntimeError("offline")
    assert not [name for name in os.environ if name.startswith("MCP_BAML_KEY_")]

    # Every other setting, such as timeouts and wire capture, is the constructor's default in both.
    source = Path("baml_src/summarization.baml").read_text()
    clients = re.findall(r"openai\.GenericClient\.new\((.*?)\n  \)", source, re.S)
    assert [re.findall(r"^\s*(\w+) = (.+),$", client, re.M) for client in clients] == [
        [
            ("model", '"gpt-oss-120b"'),
            ("base_url", '"https://api.cerebras.ai/v1"'),
            ("api_key", "env.CEREBRAS_API_KEY"),
            ("max_tokens", "4096"),
        ]
    ] * 2


@pytest.mark.parametrize("failure, sends", [(429, 1), ("connection", 1), (503, 1)])
async def test_standalone_chunk_never_repeats_a_failed_transport(
    cerebras, monkeypatch, failure, sends
):
    from mcp_server.indexing.summarization import _CALL_TALLY, _call_tally

    writer, args, calls, fail = cerebras
    fail["profile"] = failure
    monkeypatch.delenv("CEREBRAS_API_KEY")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-openai")
    writer.summarization_config.update(
        base_url="https://api.openai.com/v1", openai_model="gpt-oss-120b"
    )
    del writer.summarization_config["api_key_env"]

    async def summarize(cid):
        chunk = (cid, args["file_id"], 1, 1, "name", TRIVIAL[0])
        assert await writer.summarize_chunk(*chunk, persist=False) == "Sampled."

    for _ in range(2):
        calls.clear()
        await summarize("id-1")
        assert calls == ["profile"] * sends and _CALL_TALLY.get() is None
        calls.clear()
        assert await writer._call_direct_api("system", "prompt") == (None, None)
        assert calls == ["profile"] * sends
    calls.clear()
    with _call_tally() as tally:
        await summarize("id-1")
        await summarize("id-2")
        assert _CALL_TALLY.get() is tally and tally.work.generation_calls == sends + 2
    assert calls == ["profile"] * sends


@pytest.mark.parametrize("payload", [[], None, {"data": None}, {"data": ["fixture"]}])
def test_malformed_model_list_keeps_ordinary_generation(update, monkeypatch, payload):
    from mcp_server.indexing import summarization
    from mcp_server.setup import semantic_preflight

    ctx, dispatcher, _, generations = update
    response = {"data": [{"id": "fixture"}]}
    monkeypatch.setattr(semantic_preflight, "_http_request_json", lambda *a, **kw: response)
    monkeypatch.setattr(
        summarization, "resolve_enrichment_model", semantic_preflight.resolve_enrichment_model
    )
    path = ctx.workspace_root / "price.py"
    for body in ("return self.price + 1", "return (self.price + 1)"):
        path.write_text(f"def price(self):\n    {body}\n")
        result = dispatcher.index_file(ctx, path)
        assert result.error is None and result.semantic["semantic_indexed"] == 1
        response = payload
    assert len(generations) == 2


@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
@pytest.mark.parametrize("case", ["verified", "stale", "sampling", "busy", "denied"])
async def test_lazy_generation_uses_only_verified_context(offline, monkeypatch, mode, case):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from mcp_server.indexing.lock_registry import WriteGate
    from mcp_server.indexing.summarization import LazyChunkWriter

    store, base, args, _, _ = offline
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    lines = [PLAIN[0], "NEIGHBOR = 'sibling evidence'", PLAIN[2], TRIVIAL[3]]
    _rewrite(store, args, lines)
    if case == "stale":
        Path(args["file_path"]).write_text(args["file_content"] + "unindexed = 1\n")
    if case == "denied":
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    decided = _around_decision(monkeypatch)
    prompts = []

    async def generate(system, prompt):
        prompts.append(prompt)
        if case == "sampling":
            raise RuntimeError("offline")
        return "Synthetic.", "fixture"

    async def sample(*, messages, **kwargs):
        prompts.append(messages[0].content.text)
        return SimpleNamespace(content=SimpleNamespace(text="Sampled."), model="sampled")

    writer = LazyChunkWriter(
        store.db_path,
        None,
        session=SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=True)),
            create_message=sample,
        ),
        summarization_config=base.summarization_config,
        decision_fixture=base.decision_fixture,
    )
    writer._profile_model_resolution = EnrichmentModelResolution("fixture", "fixture", "configured")
    monkeypatch.setattr(writer, "_call_profile_api", bind(_dispatch_provider, generate))
    writer.BUSY_RETRY_BASE_SECONDS = 0
    refused = []

    @contextmanager
    def fence():
        # Refuse the provider preflight that follows a finished decision.
        busy = case == "busy" and decided and not refused
        if busy:
            refused.append(1)
        yield WriteGate.BUSY if busy else WriteGate.ALLOWED

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    item = store.find_chunk_at_line(args["file_path"], 1)
    item.pop("metadata")
    writer.enqueue(item, write_fence=fence)
    try:
        while not writer.queue.empty():
            await writer._summarize_queued(writer.queue.get_nowait())
    finally:
        await writer.stop()
    supplied = ["sibling evidence" in prompt for prompt in prompts]
    context = mode == "enforce" and case != "stale"
    if case == "denied":
        assert not supplied
    elif case == "sampling":
        assert supplied == [context, False]
    else:
        assert supplied == [context]
    assert not any("unindexed" in prompt for prompt in prompts)
    if mode == "off" or case in ("stale", "denied"):
        assert not decided
    else:
        # Shadow retries a decision which never scored. Enforce has already finished it.
        assert len(decided) == 1 + (mode == "shadow" and case == "busy")
