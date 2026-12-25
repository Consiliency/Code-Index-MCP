"""Tests for mcp_server/indexing/summarization.py — ChunkWriter and LazyChunkWriter."""

import asyncio
import contextlib
import hashlib
import importlib
import json
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.config.settings import get_settings
from mcp_server.indexing.summarization import (
    ChunkWriter,
    ComprehensiveChunkWriter,
    FileBatchSummarizer,
    GeneratedSummary,
    LazyChunkWriter,
    SummaryGenerationResult,
)
from mcp_server.setup.semantic_preflight import EnrichmentModelResolution
from mcp_server.storage.sqlite_store import SQLiteStore


def test_baml_v1_generated_specs_keep_source_and_chunk_identity(monkeypatch):
    from baml_sdk import ChunkInput, SummarizeChunkAlone_spec_sync, SummarizeFileChunks_spec_sync

    monkeypatch.setenv("CEREBRAS_API_KEY", "dummy-offline")
    batch = SummarizeFileChunks_spec_sync(
        language="python",
        file_path="sample.py",
        file_content="def alpha(): return 1",
        chunks=[
            ChunkInput(
                chunk_id="chunk-1",
                symbol="alpha",
                node_type="function_definition",
                line_start=1,
                line_end=1,
                content="return 1",
            )
        ],
    )
    messages = batch.prompt_sync().messages_sync()
    assert [message.role for message in messages] == ["system", "user"]
    assert "chunk_id" in messages[0].content
    assert messages[1].content.index("Full source file:") < messages[1].content.index(
        "chunk_id: chunk-1"
    )
    assert "return 1" in messages[1].content
    assert batch.requested_model_sync() == "gpt-oss-120b"
    parsed = batch.parse_sync('{"summaries":[{"chunk_id":"chunk-1","summary":"Returns one."}]}')
    assert parsed.summaries[0].chunk_id == "chunk-1"

    single = SummarizeChunkAlone_spec_sync(
        language="python",
        symbol="alpha",
        line_start=1,
        line_end=1,
        content="return 1",
        parent_context="",
        file_context="sample.py",
    )
    assert 'Set chunk_id to "alpha"' in single.prompt_sync().messages_sync()[1].content
    request = single.build_request_sync()
    assert request.method == "POST"
    assert request.url == "https://api.cerebras.ai/v1/chat/completions"
    assert json.loads(request.body)["max_tokens"] == 4096
    assert (
        single.parse_sync('{"chunk_id":"alpha","summary":"Returns one."}').summary == "Returns one."
    )


@pytest.mark.asyncio
async def test_baml_v1_batch_call_uses_generated_chunk_model(tmp_path, monkeypatch):
    import baml_sdk

    seen = {}

    async def fake_batch(**kwargs):
        seen.update(kwargs)
        return baml_sdk.FileSummaryResult(
            summaries=[baml_sdk.ChunkSummary(chunk_id="chunk-1", summary="Returns one.")]
        )

    monkeypatch.setattr(baml_sdk, "SummarizeFileChunks", fake_batch)
    monkeypatch.setenv("CEREBRAS_API_KEY", "dummy-offline")
    summarizer = FileBatchSummarizer(db_path=str(tmp_path / "summaries.db"), qdrant_client=None)
    summaries = await summarizer._call_batch_api(
        file_id=1,
        file_path="sample.py",
        file_content="def alpha(): return 1",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "language": "python",
                "node_type": "function_definition",
                "line_start": 1,
                "line_end": 1,
                "content": "return 1",
            }
        ],
        symbol_map={},
    )
    assert seen["chunks"][0].chunk_id == "chunk-1"
    assert summaries[0].summary == "Returns one."


def _seed_chunk_summary_tables(db_path: Path, tmp_path: Path) -> tuple[SQLiteStore, int]:
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)
    source_file = tmp_path / "sample.py"
    source_file.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=source_file,
        relative_path="sample.py",
        language="python",
        size=source_file.stat().st_size,
        content_hash="content-hash-1",
    )
    return store, file_id


def _store_chunk(
    store: SQLiteStore,
    *,
    file_id: int,
    chunk_id: str,
    content: str,
    line_start: int,
    line_end: int,
    symbol: str | None = None,
) -> None:
    symbol_id = None
    if symbol is not None:
        symbol_id = store.store_symbol(
            file_id=file_id,
            name=symbol,
            kind="function",
            line_start=line_start,
            line_end=line_end,
        )
    store.store_chunk(
        file_id=file_id,
        content=content,
        content_start=0,
        content_end=len(content),
        line_start=line_start,
        line_end=line_end,
        chunk_id=chunk_id,
        node_id=f"node-{chunk_id}",
        treesitter_file_id=f"tree-{chunk_id}",
        symbol_id=symbol_id,
        language="python",
        node_type="function_definition",
    )


def test_summary_generation_result_normalizes_immutable_items_and_ids():
    source_items = [SimpleNamespace(chunk_id="chunk-1", summary="Summary text")]
    source_missing = ["chunk-2"]
    result = SummaryGenerationResult(
        chunks_attempted=2,
        summaries_written=1,
        missing_chunk_ids=source_missing,
        summaries=source_items,
    )

    source_items.append(SimpleNamespace(chunk_id="chunk-2", summary="Late mutation"))
    source_missing.append("chunk-3")

    assert result.summaries == (GeneratedSummary("chunk-1", "Summary text"),)
    assert result.missing_chunk_ids == ("chunk-2",)
    assert result.to_dict()["summaries"] == [{"chunk_id": "chunk-1", "summary": "Summary text"}]
    with pytest.raises(TypeError):
        iter(result)


class TestChunkWriterInit:
    def test_module_imports_with_default_install_client_dependency(self):
        module = importlib.import_module("mcp_server.indexing.summarization")
        assert hasattr(module, "ChunkWriter")

    def test_defaults_to_empty_summarization_config(self):
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw.summarization_config == {}

    def test_stores_provided_summarization_config(self):
        cfg = {"base_url": "http://localhost:8080", "model_name": "my-model"}
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None, summarization_config=cfg)
        assert cw.summarization_config == cfg

    def test_stores_db_path_and_qdrant_client(self):
        cw = ChunkWriter(db_path="/data/code.db", qdrant_client="fake-client")
        assert cw.db_path == "/data/code.db"
        assert cw.qdrant_client == "fake-client"

    def test_has_direct_api_true_when_base_url_set(self):
        cw = ChunkWriter(
            db_path="/tmp/test.db",
            qdrant_client=None,
            summarization_config={"base_url": "http://localhost:8080"},
        )
        assert cw._has_direct_api() is True

    def test_has_direct_api_true_when_anthropic_api_key_set(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw._has_direct_api() is True

    def test_has_direct_api_true_when_openai_api_key_set(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw._has_direct_api() is True

    def test_has_direct_api_false_when_no_keys_and_no_base_url(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw._has_direct_api() is False

    @pytest.mark.asyncio
    async def test_profile_api_closes_async_openai_client(self, monkeypatch):
        closed = {"value": False}

        class FakeCompletions:
            async def create(self, **_kwargs):
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="summary text"))]
                )

        class FakeChat:
            def __init__(self):
                self.completions = FakeCompletions()

        class FakeAsyncOpenAI:
            def __init__(self, **_kwargs):
                self.chat = FakeChat()

            async def close(self):
                closed["value"] = True

        monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
        monkeypatch.setattr("openai.AsyncOpenAI", FakeAsyncOpenAI)

        writer = ChunkWriter(
            db_path="/tmp/test.db",
            qdrant_client=None,
            summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
        )
        monkeypatch.setattr(
            writer,
            "_resolve_effective_profile_model",
            lambda: EnrichmentModelResolution(
                configured_model="chat",
                effective_model="chat",
                resolution_strategy="configured",
            ),
        )

        summary_text, model_name = await writer._call_profile_api("system", "prompt")

        assert summary_text == "summary text"
        assert model_name == "chat"
        assert closed["value"] is True

    def test_build_api_file_context_uses_smaller_budget_for_doc_like_languages(self):
        writer = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        file_content = ("0123456789" * 900)[:9000]

        markdown_context = writer._build_api_file_context(
            language="markdown",
            file_content=file_content,
            chunk_content="small chunk",
        )
        python_context = writer._build_api_file_context(
            language="python",
            file_content=file_content,
            chunk_content="small chunk",
        )

        assert "... [file truncated for context window]" in markdown_context
        assert file_content[:8000] in markdown_context
        assert len(markdown_context) < len(python_context)
        assert "... [file truncated for context window]" not in python_context

    def test_build_api_file_context_omits_full_file_when_chunk_is_already_large(self):
        writer = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)

        context = writer._build_api_file_context(
            language="markdown",
            file_content="a" * 9000,
            chunk_content="b" * 5000,
        )

        assert context == ""

    def test_has_sampling_capability_false_when_session_is_none(self):
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw._has_sampling_capability() is False

    def test_can_summarize_false_when_no_api_and_no_session(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("CEREBRAS_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cw = ChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert cw.can_summarize() is False

    def test_can_summarize_true_when_base_url_in_config(self):
        cw = ChunkWriter(
            db_path="/tmp/test.db",
            qdrant_client=None,
            summarization_config={"base_url": "http://vllm:8000"},
        )
        assert cw.can_summarize() is True


@pytest.mark.asyncio
async def test_repo_scope_timeout_returns_prompt_blocker_even_if_summary_call_ignores_cancel(
    tmp_path,
    monkeypatch,
):
    db_path = tmp_path / "code.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-1",
        content="def beta():\n    return 2\n",
        line_start=1,
        line_end=2,
        symbol="beta",
    )

    lingered = asyncio.Event()

    async def _late_call(*_args, **_kwargs):
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
            lingered.set()
            return [SimpleNamespace(chunk_id="chunk-1", summary="late summary")]
        return [SimpleNamespace(chunk_id="chunk-1", summary="on-time summary")]

    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "timeout_s": 0.05},
    )
    monkeypatch.setattr(summarizer, "_call_profile_batch_api", _late_call)

    started = time.perf_counter()
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def beta():\n    return 2\n",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "file_id": file_id,
                "line_start": 1,
                "line_end": 2,
                "content": "def beta():\n    return 2\n",
                "node_type": "function_definition",
                "parent_chunk_id": None,
                "language": "python",
                "symbol_id": None,
            }
        ],
        call_timeout_seconds=0.05,
    )
    elapsed = time.perf_counter() - started

    assert result.blocked_call_reason == "timeout"
    assert elapsed < 0.4
    await asyncio.sleep(0.3)
    assert lingered.is_set() is True
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM chunk_summaries").fetchone()
    assert int(row[0]) == 0


class TestLazyChunkWriterInit:
    def test_constructor_without_summarization_config_defaults_to_empty(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert lw.summarization_config == {}

    def test_constructor_accepts_summarization_config(self):
        cfg = {"base_url": "http://vllm:8000", "model_name": "qwen"}
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None, summarization_config=cfg)
        assert lw.summarization_config == cfg

    def test_inherits_chunk_writer(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert isinstance(lw, ChunkWriter)

    def test_queue_initialized_as_asyncio_queue(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert isinstance(lw.queue, asyncio.Queue)

    def test_task_starts_as_none(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        assert lw._task is None

    def test_update_session_replaces_session_attribute(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        mock_session = object()
        lw.update_session(mock_session)
        assert lw.session is mock_session

    def test_enqueue_puts_item_in_queue(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        chunk = {"chunk_id": "foo.py:1", "content": "x = 1", "language": "python"}
        lw.enqueue(chunk)
        assert lw.queue.qsize() == 1

    def test_enqueue_multiple_items(self):
        lw = LazyChunkWriter(db_path="/tmp/test.db", qdrant_client=None)
        for i in range(5):
            lw.enqueue({"chunk_id": f"foo.py:{i}"})
        assert lw.queue.qsize() == 5

    def test_summarization_config_passed_through_to_has_direct_api(self):
        lw = LazyChunkWriter(
            db_path="/tmp/test.db",
            qdrant_client=None,
            summarization_config={"base_url": "http://localhost:11434"},
        )
        assert lw._has_direct_api() is True


def test_prompt_fingerprint_names_the_server_only(tmp_path):
    from mcp_server.indexing import summarization

    def fingerprint(base_url):
        config = {"base_url": base_url, "model_name": "chat", "profile_id": "p"}
        return FileBatchSummarizer(
            db_path=str(tmp_path / "summaries.db"), qdrant_client=None, summarization_config=config
        )._prompt_fingerprint()

    # Stored summaries are reused only while the fingerprint of their address stays the same.
    for address in ("http://ai:8002/v1", "HTTPS://Models.example/v1/", " http://ai/v1 ", ""):
        parts = (
            summarization._SYSTEM_PROMPT,
            summarization._USER_PROMPT_TEMPLATE,
            address,
            "chat",
            "p",
        )
        assert fingerprint(address) == hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
    for address in ("http://user:one@ai:8002/v1", "http://two@ai:8002/v1", "http://ai:8002/v1?k=3"):
        assert fingerprint(address) == fingerprint("http://ai:8002/v1")


@pytest.mark.asyncio
async def test_file_batch_summarizer_persists_authoritative_audit_metadata(tmp_path):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://ai:8002/v1",
            "model_name": "chat",
            "profile_id": "oss_high",
        },
    )

    async def _fake_batch_api(*_args, **_kwargs):
        return [SimpleNamespace(chunk_id="chunk-1", summary="Semantic summary")]

    summarizer._call_profile_batch_api = _fake_batch_api  # type: ignore[method-assign]
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
        resolution_strategy="single_served_model_for_chat_alias",
        available_models=["cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"],
        models_probe_verified=True,
    )
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def alpha():\n    return 1\n",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "line_start": 1,
                "line_end": 2,
                "node_type": "function_definition",
                "symbol_id": None,
            }
        ],
        symbol_map={},
        persist=True,
    )

    stored = store.get_chunk_summary("chunk-1")
    assert result.summaries_written == 1
    assert result.missing_chunk_ids == ()
    assert stored is not None
    assert stored["is_authoritative"] is True
    assert stored["provider_name"] == "openai_compatible"
    assert stored["profile_id"] == "oss_high"
    assert stored["prompt_fingerprint"]
    assert stored["audit_metadata"]["llm_model"] == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    assert stored["audit_metadata"]["configured_model_name"] == "chat"
    assert (
        stored["audit_metadata"]["effective_model_name"] == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    )
    assert (
        stored["audit_metadata"]["model_resolution_strategy"]
        == "single_served_model_for_chat_alias"
    )


@pytest.mark.asyncio
async def test_file_batch_summarizer_reports_missing_chunks_without_claiming_success(tmp_path):
    db_path = tmp_path / "summaries.db"
    _, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )

    async def _fake_batch_api(*_args, **_kwargs):
        return [SimpleNamespace(chunk_id="chunk-1", summary="Only one summary")]

    summarizer._call_profile_batch_api = _fake_batch_api  # type: ignore[method-assign]
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="fake-model",
        resolution_strategy="injected_test_model",
    )
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        chunks=[
            {"chunk_id": "chunk-1", "line_start": 1, "line_end": 2, "node_type": "function"},
            {"chunk_id": "chunk-2", "line_start": 4, "line_end": 5, "node_type": "function"},
        ],
        symbol_map={},
        persist=True,
    )

    assert result.summaries_written == 1
    assert result.missing_chunk_ids == ("chunk-2",)


@pytest.mark.asyncio
async def test_file_batch_summarizer_uses_profile_batch_recovery_before_topological_fallback_for_large_files(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    topological_called = {"value": False}
    profile_attempts = {"count": 0}
    profile_batches: list[list[str]] = []

    async def _raise_large(*_args, **_kwargs):
        raise importlib.import_module("mcp_server.indexing.summarization").FileTooLargeError("big")

    async def _fake_profile_batch(
        file_id, file_path, file_content, chunks, symbol_map, *, cancel_check
    ):
        assert not cancel_check()
        del file_id, file_path, file_content, symbol_map
        profile_attempts["count"] += 1
        if profile_attempts["count"] == 1:
            raise importlib.import_module("mcp_server.indexing.summarization").FileTooLargeError(
                "big"
            )
        profile_batches.append([chunk["chunk_id"] for chunk in chunks])
        return [
            SimpleNamespace(chunk_id=chunk["chunk_id"], summary=f"summary for {chunk['chunk_id']}")
            for chunk in chunks
        ]

    async def _should_not_run(*_args, **_kwargs):
        topological_called["value"] = True
        raise AssertionError(
            "topological fallback should not run when bounded profile recovery succeeds"
        )

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _raise_large  # type: ignore[method-assign]
    summarizer._call_profile_batch_api = _fake_profile_batch  # type: ignore[method-assign]
    summarizer._summarize_topological = _should_not_run  # type: ignore[method-assign]
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="fake-model",
        resolution_strategy="injected_test_model",
    )
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="x"
        * (
            importlib.import_module("mcp_server.indexing.summarization")._BATCH_FILE_SIZE_THRESHOLD
            + 1
        ),
        chunks=[
            {
                "chunk_id": f"chunk-{idx}",
                "line_start": idx,
                "line_end": idx,
                "node_type": "function",
                "language": "markdown",
            }
            for idx in range(1, 67)
        ],
        symbol_map={},
        persist=True,
    )

    assert topological_called["value"] is False
    assert profile_batches == [[f"chunk-{idx}" for idx in range(1, 67)]]
    assert result.summaries_written == 66
    assert result.missing_chunk_ids == ()
    stored = store.get_chunk_summary("chunk-1")
    assert stored is not None
    assert stored["is_authoritative"] is True
    assert stored["provider_name"] == "openai_compatible"


@pytest.mark.asyncio
async def test_file_batch_summarizer_tracks_missing_chunks_after_large_file_profile_batch_recovery(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://ai:8002/v1",
            "model_name": "chat",
            "profile_id": "oss_high",
        },
    )
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
        resolution_strategy="single_served_model_for_chat_alias",
        available_models=["cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"],
        models_probe_verified=True,
    )

    async def _raise_large(*_args, **_kwargs):
        raise importlib.import_module("mcp_server.indexing.summarization").FileTooLargeError("big")

    profile_api_calls: list[list[str]] = []
    chunk_ids = [f"chunk-{idx}" for idx in range(1, 66 + 1)]

    async def _fake_profile_api(_system: str, prompt: str, **_kwargs) -> tuple[str, str]:
        prompt_chunk_ids = re.findall(r"chunk_id: ([^\n]+)", prompt)
        profile_api_calls.append(prompt_chunk_ids)
        if len(profile_api_calls) == 1:
            returned_ids = prompt_chunk_ids[:64]
        else:
            returned_ids = prompt_chunk_ids[:1]
        payload = {
            "summaries": [
                {"chunk_id": chunk_id, "summary": f"Summary for {chunk_id}. Still concise."}
                for chunk_id in returned_ids
            ]
        }
        return json.dumps(payload), "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"

    async def _should_not_run(*_args, **_kwargs):
        raise AssertionError(
            "topological fallback should not run when large-file profile batches succeed"
        )

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _raise_large  # type: ignore[method-assign]
    summarizer._call_profile_api = _fake_profile_api  # type: ignore[method-assign]
    summarizer._summarize_topological = _should_not_run  # type: ignore[method-assign]
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.md"),
        file_content="x"
        * (
            importlib.import_module("mcp_server.indexing.summarization")._BATCH_FILE_SIZE_THRESHOLD
            + 1
        ),
        chunks=[
            {
                "chunk_id": chunk_id,
                "line_start": idx,
                "line_end": idx,
                "node_type": "paragraph",
                "language": "markdown",
            }
            for idx, chunk_id in enumerate(chunk_ids, start=1)
        ],
        symbol_map={},
        persist=True,
    )

    assert profile_api_calls[0] == chunk_ids[:64]
    assert profile_api_calls[1] == chunk_ids[64:]
    assert result.summaries_written == 65
    assert result.missing_chunk_ids == ("chunk-66",)
    stored = store.get_chunk_summary("chunk-1")
    assert stored is not None
    assert stored["is_authoritative"] is True
    assert stored["provider_name"] == "openai_compatible"
    assert stored["profile_id"] == "oss_high"
    assert stored["audit_metadata"]["configured_model_name"] == "chat"
    assert (
        stored["audit_metadata"]["effective_model_name"] == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    )


@pytest.mark.asyncio
async def test_file_batch_summarizer_falls_back_to_topological_path_when_large_file_profile_recovery_fails(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    _, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    topological_called = {"value": False}
    profile_attempts = {"count": 0}

    async def _raise_large(*_args, **_kwargs):
        raise importlib.import_module("mcp_server.indexing.summarization").FileTooLargeError("big")

    async def _raise_profile(*_args, **_kwargs):
        profile_attempts["count"] += 1
        raise RuntimeError("profile batch failed")

    async def _fake_topological(*args, **kwargs):
        del args, kwargs
        topological_called["value"] = True
        return (
            GeneratedSummary("chunk-1", "Summary one"),
            GeneratedSummary("chunk-2", "Summary two"),
        )

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _raise_large  # type: ignore[method-assign]
    summarizer._call_profile_batch_api = _raise_profile  # type: ignore[method-assign]
    summarizer._summarize_topological = _fake_topological  # type: ignore[method-assign]
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="x"
        * (
            importlib.import_module("mcp_server.indexing.summarization")._BATCH_FILE_SIZE_THRESHOLD
            + 1
        ),
        chunks=[
            {"chunk_id": "chunk-1", "line_start": 1, "line_end": 2, "node_type": "function"},
            {"chunk_id": "chunk-2", "line_start": 3, "line_end": 4, "node_type": "function"},
        ],
        symbol_map={},
        persist=False,
    )

    assert topological_called["value"] is True
    assert profile_attempts["count"] == 1
    assert result.summaries_written == result.summaries_committed == 0
    assert len(result.summaries) == result.work.generated_targets == 2
    assert result.remaining_chunks == 2 and not result.scope_drained


@pytest.mark.asyncio
async def test_file_batch_summarizer_preserves_authoritative_metadata_on_batch_runtime_fallback(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    profile_id = get_settings().get_semantic_default_profile()
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            **get_settings().get_profile_summarization_config(profile_id),
            "profile_id": profile_id,
        },
    )
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
        resolution_strategy="single_served_model_for_chat_alias",
        available_models=["cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"],
        models_probe_verified=True,
    )

    async def _raise_runtime_mismatch(*_args, **_kwargs):
        raise ImportError("generated client is incompatible with baml-bridge")

    async def _fake_profile_api(_system: str, _prompt: str, **_kwargs) -> tuple[str, str]:
        return "Recovered authoritative summary", "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _raise_runtime_mismatch  # type: ignore[method-assign]
    summarizer._call_profile_api = _fake_profile_api  # type: ignore[method-assign]
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def alpha():\n    return 1\n",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "line_start": 1,
                "line_end": 2,
                "node_type": "function_definition",
                "language": "python",
                "symbol_id": None,
            }
        ],
        symbol_map={},
        persist=True,
    )

    stored = store.get_chunk_summary("chunk-1")
    assert result.summaries_written == 1
    assert result.authoritative_chunks == 1
    assert result.missing_chunk_ids == ()
    assert stored is not None
    assert stored["summary_text"] == "Recovered authoritative summary"
    assert stored["is_authoritative"] is True
    assert stored["provider_name"] == "openai_compatible"
    assert stored["profile_id"] == profile_id
    assert stored["audit_metadata"]["llm_model"] == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    assert stored["audit_metadata"]["configured_model_name"] == "chat"
    assert (
        stored["audit_metadata"]["effective_model_name"] == "cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"
    )


@pytest.mark.asyncio
async def test_file_batch_summarizer_prefers_profile_batch_path_when_base_url_is_configured(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    profile_id = get_settings().get_semantic_default_profile()
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            **get_settings().get_profile_summarization_config(profile_id),
            "profile_id": profile_id,
        },
    )
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
        resolution_strategy="single_served_model_for_chat_alias",
        available_models=["cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit"],
        models_probe_verified=True,
    )

    async def _should_not_call_baml_batch(*_args, **_kwargs):
        raise AssertionError("configured profile batch path should bypass the BAML batch path")

    async def _fake_profile_batch(*_args, **_kwargs):
        return [SimpleNamespace(chunk_id="chunk-1", summary="Recovered authoritative summary")]

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _should_not_call_baml_batch  # type: ignore[method-assign]
    summarizer._call_profile_batch_api = _fake_profile_batch  # type: ignore[method-assign]
    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def alpha():\n    return 1\n",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "line_start": 1,
                "line_end": 2,
                "node_type": "function_definition",
                "language": "python",
                "symbol_id": None,
            }
        ],
        symbol_map={},
        persist=True,
    )

    stored = store.get_chunk_summary("chunk-1")
    assert result.summaries_written == 1
    assert result.authoritative_chunks == 1
    assert result.missing_chunk_ids == ()
    assert stored is not None
    assert stored["summary_text"] == "Recovered authoritative summary"
    assert stored["provider_name"] == "openai_compatible"
    assert stored["profile_id"] == profile_id


@pytest.mark.asyncio
async def test_file_batch_summarizer_uses_profile_batch_fallback_before_per_chunk_recovery(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store, file_id = _seed_chunk_summary_tables(db_path, tmp_path)
    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://ai:8002/v1",
            "model_name": "chat",
            "profile_id": "oss_high",
        },
    )

    async def _raise_runtime_mismatch(*_args, **_kwargs):
        raise ImportError("generated client is incompatible with baml-bridge")

    async def _fake_profile_batch(*_args, **_kwargs):
        return [
            GeneratedSummary("chunk-1", "Summary one. Still concise."),
            GeneratedSummary("chunk-2", "Summary two. Still concise."),
        ]

    async def _should_not_run(*_args, **_kwargs):
        raise AssertionError(
            "per-chunk fallback should not run when profile batch fallback succeeds"
        )

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    summarizer._call_batch_api = _raise_runtime_mismatch  # type: ignore[method-assign]
    summarizer._call_profile_batch_api = _fake_profile_batch  # type: ignore[method-assign]
    summarizer._summarize_topological = _should_not_run  # type: ignore[method-assign]
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="fake-model",
        resolution_strategy="injected_test_model",
    )

    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(tmp_path / "sample.py"),
        file_content="def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        chunks=[
            {
                "chunk_id": "chunk-1",
                "line_start": 1,
                "line_end": 2,
                "node_type": "function_definition",
                "language": "python",
                "symbol_id": None,
            },
            {
                "chunk_id": "chunk-2",
                "line_start": 4,
                "line_end": 5,
                "node_type": "function_definition",
                "language": "python",
                "symbol_id": None,
            },
        ],
        symbol_map={},
        persist=True,
    )

    stored_one = store.get_chunk_summary("chunk-1")
    stored_two = store.get_chunk_summary("chunk-2")
    assert result.summaries_written == 2
    assert result.missing_chunk_ids == ()
    assert stored_one is not None
    assert stored_two is not None
    assert stored_one["summary_text"] == "Summary one. Still concise."
    assert stored_two["summary_text"] == "Summary two. Still concise."


def test_default_oss_high_profile_exposes_direct_summarization_config():
    settings = get_settings()
    profile_id = settings.get_semantic_default_profile()
    config = settings.get_profile_summarization_config(profile_id)

    assert profile_id == "oss_high"
    assert config["base_url"] == "http://ai:8002/v1"
    assert config["model_name"] == "chat"


def test_fetch_unsummarized_rows_filters_scope_before_limit(tmp_path):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    off_scope = tmp_path / "off_scope.py"
    off_scope.write_text("def off_scope():\n    return 0\n", encoding="utf-8")
    off_scope_file_id = store.store_file(
        repo_id,
        path=off_scope,
        relative_path="off_scope.py",
        language="python",
        size=off_scope.stat().st_size,
        content_hash="off-scope-hash",
    )
    _store_chunk(
        store,
        file_id=off_scope_file_id,
        chunk_id="chunk-off-scope",
        content="def off_scope():\n    return 0\n",
        line_start=1,
        line_end=2,
        symbol="off_scope",
    )

    in_scope = tmp_path / "in_scope.py"
    in_scope.write_text("def in_scope():\n    return 1\n", encoding="utf-8")
    in_scope_file_id = store.store_file(
        repo_id,
        path=in_scope,
        relative_path="in_scope.py",
        language="python",
        size=in_scope.stat().st_size,
        content_hash="in-scope-hash",
    )
    _store_chunk(
        store,
        file_id=in_scope_file_id,
        chunk_id="chunk-in-scope",
        content="def in_scope():\n    return 1\n",
        line_start=1,
        line_end=2,
        symbol="in_scope",
    )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    rows = writer._fetch_unsummarized_rows(limit=1, target_paths=[in_scope])

    assert len(rows) == 1
    assert rows[0][0] == "chunk-in-scope"
    assert rows[0][9] == str(in_scope)


@pytest.mark.parametrize(
    "summary_state", ["valid", "prompt", "profile", "non_authoritative", "null_authority"]
)
def test_scoped_writer_selects_summaries_outside_active_contract(tmp_path, summary_state):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)
    source = tmp_path / "module.py"
    source.write_text("def alpha(): pass\n")
    file_id = store.store_file(repo_id, path=source, relative_path="module.py")
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-1",
        content="def alpha(): pass",
        line_start=1,
        line_end=1,
    )
    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"profile_id": "profile-a", "model_name": "fixture"},
    )
    store.store_chunk_summary(
        "chunk-1",
        file_id,
        1,
        1,
        "summary",
        llm_model="fixture",
        profile_id="profile-b" if summary_state == "profile" else "profile-a",
        prompt_fingerprint=("stale" if summary_state == "prompt" else writer._prompt_fingerprint()),
        is_authoritative=summary_state not in {"non_authoritative", "null_authority"},
    )
    if summary_state == "null_authority":
        with store._get_connection() as connection:
            connection.execute(
                "UPDATE chunk_summaries SET is_authoritative = NULL WHERE chunk_hash = ?",
                ("chunk-1",),
            )
    expected = summary_state != "valid"
    assert bool(writer._fetch_unsummarized_rows(limit=1, target_paths=[source])) is expected
    assert writer._count_unsummarized_rows(target_paths=[source]) == int(expected)


@pytest.mark.asyncio
async def test_process_scope_drains_multiple_batches_for_target_scope(tmp_path, monkeypatch):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.py"
    target.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.py",
        language="python",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-1",
        content="def alpha():\n    return 1\n",
        line_start=1,
        line_end=2,
        symbol="alpha",
    )
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-2",
        content="def beta():\n    return 2\n",
        line_start=4,
        line_end=5,
        symbol="beta",
    )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    batch_order: list[list[str]] = []

    async def _fake_summarize_file_chunks(**kwargs):
        chunk_ids = [chunk["chunk_id"] for chunk in kwargs["chunks"]]
        batch_order.append(chunk_ids)
        for chunk_id in chunk_ids:
            store.store_chunk_summary(
                chunk_hash=chunk_id,
                file_id=file_id,
                chunk_start=1,
                chunk_end=2,
                summary_text=f"summary for {chunk_id}",
                llm_model="chat",
                is_authoritative=True,
                symbol=None,
                provider_name="openai_compatible",
                profile_id="oss_high",
                prompt_fingerprint="test-fingerprint",
                audit_metadata={"provider_name": "openai_compatible"},
            )
        return SummaryGenerationResult(
            chunks_attempted=len(chunk_ids),
            summaries_written=len(chunk_ids),
            authoritative_chunks=len(chunk_ids),
            missing_chunk_ids=[],
            files_attempted=1,
            files_summarized=1,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _fake_summarize_file_chunks)

    result = await writer.process_scope(limit=1, target_paths=[target])

    assert batch_order == [["chunk-1"], ["chunk-2"]]
    assert result.summaries_written == 2
    assert result.authoritative_chunks == 2
    assert result.chunks_attempted == 2
    assert result.batches_processed == 2
    assert result.remaining_chunks == 0
    assert result.scope_drained is True
    assert result.missing_chunk_ids == ()


@pytest.mark.asyncio
async def test_process_scope_retries_large_file_profile_recovery_until_backlog_is_drained(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.md"
    target.write_text("x" * 32, encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.md",
        language="markdown",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    for idx in range(1, 4):
        _store_chunk(
            store,
            file_id=file_id,
            chunk_id=f"chunk-{idx}",
            content=f"paragraph {idx}",
            line_start=idx,
            line_end=idx,
            symbol=f"chunk_{idx}",
        )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://ai:8002/v1",
            "model_name": "chat",
            "profile_id": "oss_high",
        },
    )

    async def _raise_large(*_args, **_kwargs):
        raise importlib.import_module("mcp_server.indexing.summarization").FileTooLargeError("big")

    call_index = {"value": 0}
    seen_batches: list[list[str]] = []

    async def _fake_profile_batch(
        file_id, file_path, file_content, chunks, symbol_map, *, cancel_check
    ):
        assert not cancel_check()
        del file_path, file_content, symbol_map
        call_index["value"] += 1
        chunk_ids = [chunk["chunk_id"] for chunk in chunks]
        seen_batches.append(chunk_ids)
        if call_index["value"] == 1:
            chunk_ids = chunk_ids[:1]
        for chunk_id in chunk_ids:
            store.store_chunk_summary(
                chunk_hash=chunk_id,
                file_id=file_id,
                chunk_start=1,
                chunk_end=1,
                summary_text=f"summary for {chunk_id}",
                llm_model="chat",
                is_authoritative=True,
                symbol=None,
                provider_name="openai_compatible",
                profile_id="oss_high",
                prompt_fingerprint="test-fingerprint",
                audit_metadata={"provider_name": "openai_compatible", "profile_id": "oss_high"},
            )
        return [
            SimpleNamespace(chunk_id=chunk_id, summary=f"summary for {chunk_id}")
            for chunk_id in chunk_ids
        ]

    async def _should_not_run(*_args, **_kwargs):
        raise AssertionError(
            "topological fallback should not run when large-file profile recovery keeps making progress"
        )

    monkeypatch.setenv("OPENAI_API_KEY", "dummy-local-key")
    monkeypatch.setattr(writer, "_call_batch_api", _raise_large)
    monkeypatch.setattr(writer, "_call_profile_batch_api", _fake_profile_batch)
    monkeypatch.setattr(writer, "_summarize_topological", _should_not_run)
    writer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="fake-model",
        resolution_strategy="injected_test_model",
    )

    result = await writer.process_scope(limit=10, target_paths=[target])

    assert seen_batches == [["chunk-1", "chunk-2", "chunk-3"], ["chunk-2", "chunk-3"]]
    assert result.summaries_written == 3
    assert result.authoritative_chunks == 3
    assert result.chunks_attempted == 5
    assert result.missing_chunk_ids == () and result.scope_drained


@pytest.mark.asyncio
async def test_process_scope_caps_doc_like_file_batches_and_resumes_progress(tmp_path, monkeypatch):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.md"
    target.write_text("doc\n" * 40, encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.md",
        language="markdown",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    for idx in range(1, 21):
        symbol_id = store.store_symbol(
            file_id=file_id,
            name=f"chunk_{idx}",
            kind="paragraph",
            line_start=idx,
            line_end=idx,
        )
        store.store_chunk(
            file_id=file_id,
            content=f"paragraph {idx}",
            content_start=0,
            content_end=len(f"paragraph {idx}"),
            line_start=idx,
            line_end=idx,
            chunk_id=f"chunk-{idx}",
            node_id=f"node-chunk-{idx}",
            treesitter_file_id=f"tree-chunk-{idx}",
            symbol_id=symbol_id,
            language="markdown",
            node_type="paragraph",
        )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    batch_order: list[list[str]] = []

    async def _fake_summarize_file_chunks(**kwargs):
        chunk_ids = [chunk["chunk_id"] for chunk in kwargs["chunks"]]
        batch_order.append(chunk_ids)
        for chunk_id in chunk_ids:
            store.store_chunk_summary(
                chunk_hash=chunk_id,
                file_id=file_id,
                chunk_start=1,
                chunk_end=1,
                summary_text=f"summary for {chunk_id}",
                llm_model="chat",
                is_authoritative=True,
                symbol=None,
                provider_name="openai_compatible",
                profile_id="oss_high",
                prompt_fingerprint="test-fingerprint",
                audit_metadata={"provider_name": "openai_compatible"},
            )
        return SummaryGenerationResult(
            chunks_attempted=len(chunk_ids),
            summaries_written=len(chunk_ids),
            authoritative_chunks=len(chunk_ids),
            missing_chunk_ids=[],
            files_attempted=1,
            files_summarized=1,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _fake_summarize_file_chunks)

    result = await writer.process_scope(limit=64, target_paths=[target])

    assert [len(batch) for batch in batch_order] == [16, 4]
    assert batch_order[0][0] == "chunk-1"
    assert batch_order[0][-1] == "chunk-16"
    assert batch_order[1] == ["chunk-17", "chunk-18", "chunk-19", "chunk-20"]
    assert result.summaries_written == 20
    assert result.authoritative_chunks == 20
    assert result.chunks_attempted == 20
    assert result.batches_processed == 2
    assert result.remaining_chunks == 0
    assert result.scope_drained is True


@pytest.mark.asyncio
async def test_process_scope_uses_smaller_doc_batch_cap_for_repo_scope(tmp_path, monkeypatch):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("doc\n" * 20, encoding="utf-8")
    second.write_text("doc\n" * 20, encoding="utf-8")

    for file_path, content_hash in ((first, "first-hash"), (second, "second-hash")):
        file_id = store.store_file(
            repo_id,
            path=file_path,
            relative_path=file_path.name,
            language="markdown",
            size=file_path.stat().st_size,
            content_hash=content_hash,
        )
        for idx in range(1, 11):
            symbol_id = store.store_symbol(
                file_id=file_id,
                name=f"{file_path.stem}_{idx}",
                kind="paragraph",
                line_start=idx,
                line_end=idx,
            )
            store.store_chunk(
                file_id=file_id,
                content=f"{file_path.stem} paragraph {idx}",
                content_start=0,
                content_end=len(f"{file_path.stem} paragraph {idx}"),
                line_start=idx,
                line_end=idx,
                chunk_id=f"{file_path.stem}-chunk-{idx}",
                node_id=f"{file_path.stem}-node-{idx}",
                treesitter_file_id=f"{file_path.stem}-tree-{idx}",
                symbol_id=symbol_id,
                language="markdown",
                node_type="paragraph",
            )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    batch_order: list[list[str]] = []

    async def _fake_summarize_file_chunks(**kwargs):
        chunk_ids = [chunk["chunk_id"] for chunk in kwargs["chunks"]]
        batch_order.append(chunk_ids)
        file_id = kwargs["file_id"]
        for chunk in kwargs["chunks"]:
            store.store_chunk_summary(
                chunk_hash=chunk["chunk_id"],
                file_id=file_id,
                chunk_start=chunk["line_start"],
                chunk_end=chunk["line_end"],
                summary_text=f"summary for {chunk['chunk_id']}",
                llm_model="chat",
                is_authoritative=True,
                symbol=None,
                provider_name="openai_compatible",
                profile_id="oss_high",
                prompt_fingerprint="test-fingerprint",
                audit_metadata={"provider_name": "openai_compatible"},
            )
        return SummaryGenerationResult(
            chunks_attempted=len(chunk_ids),
            summaries_written=len(chunk_ids),
            authoritative_chunks=len(chunk_ids),
            missing_chunk_ids=[],
            files_attempted=1,
            files_summarized=1,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _fake_summarize_file_chunks)

    result = await writer.process_scope(
        limit=64,
        target_paths=[first, second],
        max_batches=1,
    )

    assert batch_order == [[f"first-chunk-{idx}" for idx in range(1, 5)]]
    assert result.summaries_written == 4
    assert result.chunks_attempted == 4
    assert result.remaining_chunks == 16
    assert result.scope_drained is False


@pytest.mark.asyncio
async def test_process_scope_uses_single_chunk_file_window_for_repo_scope_doc_like_files(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("doc\n" * 20, encoding="utf-8")
    second.write_text("doc\n" * 20, encoding="utf-8")

    for file_path, content_hash in ((first, "first-hash"), (second, "second-hash")):
        file_id = store.store_file(
            repo_id,
            path=file_path,
            relative_path=file_path.name,
            language="markdown",
            size=file_path.stat().st_size,
            content_hash=content_hash,
        )
        for idx in range(1, 5):
            symbol_id = store.store_symbol(
                file_id=file_id,
                name=f"{file_path.stem}_{idx}",
                kind="paragraph",
                line_start=idx,
                line_end=idx,
            )
            store.store_chunk(
                file_id=file_id,
                content=f"{file_path.stem} paragraph {idx}",
                content_start=0,
                content_end=len(f"{file_path.stem} paragraph {idx}"),
                line_start=idx,
                line_end=idx,
                chunk_id=f"{file_path.stem}-chunk-{idx}",
                node_id=f"{file_path.stem}-node-{idx}",
                treesitter_file_id=f"{file_path.stem}-tree-{idx}",
                symbol_id=symbol_id,
                language="markdown",
                node_type="paragraph",
            )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    seen_windows: list[tuple[list[str], int | None]] = []

    async def _fake_summarize_file_chunks(**kwargs):
        chunk_ids = [chunk["chunk_id"] for chunk in kwargs["chunks"]]
        seen_windows.append((chunk_ids, kwargs.get("max_chunks")))
        file_id = kwargs["file_id"]
        chunk = kwargs["chunks"][0]
        store.store_chunk_summary(
            chunk_hash=chunk["chunk_id"],
            file_id=file_id,
            chunk_start=chunk["line_start"],
            chunk_end=chunk["line_end"],
            summary_text=f"summary for {chunk['chunk_id']}",
            llm_model="chat",
            is_authoritative=True,
            symbol=None,
            provider_name="openai_compatible",
            profile_id="oss_high",
            prompt_fingerprint="test-fingerprint",
            audit_metadata={"provider_name": "openai_compatible"},
        )
        return SummaryGenerationResult(
            chunks_attempted=1,
            summaries_written=1,
            authoritative_chunks=1,
            missing_chunk_ids=chunk_ids[1:],
            files_attempted=1,
            files_summarized=1,
            remaining_chunks=len(chunk_ids) - 1,
            scope_drained=False,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _fake_summarize_file_chunks)

    result = await writer.process_scope(limit=64, target_paths=[first, second], max_batches=1)

    assert seen_windows == [([f"first-chunk-{idx}" for idx in range(1, 5)], 1)]
    assert result.summaries_written == 1
    assert result.chunks_attempted == 4
    assert result.remaining_chunks == 7
    assert result.scope_drained is False


@pytest.mark.asyncio
async def test_process_scope_bounds_doc_like_topological_recovery_after_batch_failure(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.md"
    target.write_text("doc\n" * 20, encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.md",
        language="markdown",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    for idx in range(1, 11):
        symbol_id = store.store_symbol(
            file_id=file_id,
            name=f"chunk_{idx}",
            kind="paragraph",
            line_start=idx,
            line_end=idx,
        )
        store.store_chunk(
            file_id=file_id,
            content=f"paragraph {idx}",
            content_start=0,
            content_end=len(f"paragraph {idx}"),
            line_start=idx,
            line_end=idx,
            chunk_id=f"chunk-{idx}",
            node_id=f"node-chunk-{idx}",
            treesitter_file_id=f"tree-chunk-{idx}",
            symbol_id=symbol_id,
            language="markdown",
            node_type="paragraph",
        )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    summarized: list[str] = []

    async def _raise_batch(*_args, **_kwargs):
        raise RuntimeError("Request timed out.")

    async def _fake_profile(system: str, prompt: str) -> tuple[str, str]:
        line = re.search(r"lines (\d+)-", prompt)[1]
        summarized.append(f"chunk-{line}")
        return f"summary for chunk-{line}", "chat"

    monkeypatch.setattr(writer, "_call_profile_batch_api", _raise_batch)
    monkeypatch.setattr(writer, "_call_profile_api", _fake_profile)
    # Without a cached resolution, recording the model would probe the endpoint.
    writer._profile_model_resolution = EnrichmentModelResolution("chat", "chat", "configured")

    result = await writer.process_scope(limit=16, target_paths=[target], max_batches=1)

    assert summarized == ["chunk-1", "chunk-2", "chunk-3", "chunk-4"]
    assert result.summaries_written == 4
    assert result.chunks_attempted == 10
    assert result.remaining_chunks == 6
    assert result.scope_drained is False


@pytest.mark.asyncio
async def test_summarize_file_chunks_bounds_repo_scope_doc_like_backlog_and_reports_remaining(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.md"
    target.write_text("doc\n" * 12, encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.md",
        language="markdown",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    chunks = []
    for idx in range(1, 5):
        symbol_id = store.store_symbol(
            file_id=file_id,
            name=f"chunk_{idx}",
            kind="paragraph",
            line_start=idx,
            line_end=idx,
        )
        chunk = {
            "chunk_id": f"chunk-{idx}",
            "line_start": idx,
            "line_end": idx,
            "node_type": "paragraph",
            "symbol_id": symbol_id,
            "language": "markdown",
            "content": f"paragraph {idx}",
        }
        chunks.append(chunk)
        store.store_chunk(
            file_id=file_id,
            content=chunk["content"],
            content_start=0,
            content_end=len(chunk["content"]),
            line_start=idx,
            line_end=idx,
            chunk_id=chunk["chunk_id"],
            node_id=f"node-chunk-{idx}",
            treesitter_file_id=f"tree-chunk-{idx}",
            symbol_id=symbol_id,
            language="markdown",
            node_type="paragraph",
        )

    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    seen_batches: list[list[str]] = []

    async def _fake_profile_batch(
        file_id, file_path, file_content, chunks, symbol_map, *, cancel_check
    ):
        assert not cancel_check()
        del file_id, file_path, file_content, symbol_map
        seen_batches.append([chunk["chunk_id"] for chunk in chunks])
        return [SimpleNamespace(chunk_id=chunks[0]["chunk_id"], summary="Only one summary")]

    monkeypatch.setattr(summarizer, "_call_profile_batch_api", _fake_profile_batch)
    summarizer._profile_model_resolution = EnrichmentModelResolution(
        configured_model="chat",
        effective_model="fake-model",
        resolution_strategy="injected_test_model",
    )

    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(target),
        file_content=target.read_text(encoding="utf-8"),
        chunks=chunks,
        symbol_map={},
        persist=True,
        max_chunks=1,
    )

    assert seen_batches == [["chunk-1"]]
    assert result.chunks_attempted == 1
    assert result.summaries_written == 1
    assert result.authoritative_chunks == 1
    assert result.missing_chunk_ids == ("chunk-2", "chunk-3", "chunk-4")
    assert result.remaining_chunks == 3
    assert result.scope_drained is False
    assert store.get_chunk_summary("chunk-1") is not None
    assert store.get_chunk_summary("chunk-2") is None


@pytest.mark.asyncio
async def test_summarize_file_chunks_returns_exact_timeout_result_for_repo_scope_single_call(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.md"
    target.write_text("doc\n" * 12, encoding="utf-8")
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.md",
        language="markdown",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    chunks = []
    for idx in range(1, 5):
        symbol_id = store.store_symbol(
            file_id=file_id,
            name=f"chunk_{idx}",
            kind="paragraph",
            line_start=idx,
            line_end=idx,
        )
        chunk = {
            "chunk_id": f"chunk-{idx}",
            "line_start": idx,
            "line_end": idx,
            "node_type": "paragraph",
            "symbol_id": symbol_id,
            "language": "markdown",
            "content": f"paragraph {idx}",
        }
        chunks.append(chunk)
        store.store_chunk(
            file_id=file_id,
            content=chunk["content"],
            content_start=0,
            content_end=len(chunk["content"]),
            line_start=idx,
            line_end=idx,
            chunk_id=chunk["chunk_id"],
            node_id=f"node-chunk-{idx}",
            treesitter_file_id=f"tree-chunk-{idx}",
            symbol_id=symbol_id,
            language="markdown",
            node_type="paragraph",
        )

    summarizer = FileBatchSummarizer(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )

    async def _timeout_profile_batch(*_args, **_kwargs):
        raise TimeoutError("synthetic timed-out summary call")

    monkeypatch.setattr(summarizer, "_call_profile_batch_api", _timeout_profile_batch)

    result = await summarizer.summarize_file_chunks(
        file_id=file_id,
        file_path=str(target),
        file_content=target.read_text(encoding="utf-8"),
        chunks=chunks,
        symbol_map={},
        persist=True,
        max_chunks=1,
        call_timeout_seconds=17.0,
    )

    assert result.summaries_written == 0
    assert result.chunks_attempted == 1
    assert result.authoritative_chunks == 0
    assert result.missing_chunk_ids == ("chunk-1", "chunk-2", "chunk-3", "chunk-4")
    assert result.remaining_chunks == 4
    assert result.scope_drained is False
    assert result.blocked_call_reason == "timeout"
    assert result.blocked_call_file_path == str(target)
    assert result.blocked_call_chunk_ids == ("chunk-1",)
    assert result.blocked_call_timeout_seconds == 17.0
    assert store.get_chunk_summary("chunk-1") is None


@pytest.mark.asyncio
async def test_process_scope_max_batches_stops_after_one_batch(tmp_path, monkeypatch):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    target = tmp_path / "target.py"
    target.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    file_id = store.store_file(
        repo_id,
        path=target,
        relative_path="target.py",
        language="python",
        size=target.stat().st_size,
        content_hash="target-hash",
    )
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-1",
        content="def alpha():\n    return 1\n",
        line_start=1,
        line_end=2,
        symbol="alpha",
    )
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="chunk-2",
        content="def beta():\n    return 2\n",
        line_start=4,
        line_end=5,
        symbol="beta",
    )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )
    batch_order: list[list[str]] = []

    async def _fake_summarize_file_chunks(**kwargs):
        chunk_ids = [chunk["chunk_id"] for chunk in kwargs["chunks"]]
        batch_order.append(chunk_ids)
        for chunk_id in chunk_ids:
            store.store_chunk_summary(
                chunk_hash=chunk_id,
                file_id=file_id,
                chunk_start=1,
                chunk_end=2,
                summary_text=f"summary for {chunk_id}",
                llm_model="chat",
                is_authoritative=True,
                symbol=None,
                provider_name="openai_compatible",
                profile_id="oss_high",
                prompt_fingerprint="test-fingerprint",
                audit_metadata={"provider_name": "openai_compatible"},
            )
        return SummaryGenerationResult(
            chunks_attempted=len(chunk_ids),
            summaries_written=len(chunk_ids),
            authoritative_chunks=len(chunk_ids),
            missing_chunk_ids=[],
            files_attempted=1,
            files_summarized=1,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _fake_summarize_file_chunks)

    result = await writer.process_scope(limit=1, target_paths=[target], max_batches=1)

    assert batch_order == [["chunk-1"]]
    assert result.summaries_written == 1
    assert result.authoritative_chunks == 1
    assert result.chunks_attempted == 1
    assert result.batches_processed == 1
    assert result.remaining_chunks == 1
    assert result.scope_drained is False
    assert result.missing_chunk_ids == ()


@pytest.mark.asyncio
async def test_process_scope_returns_exact_timeout_result_for_repo_scope_single_call(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "summaries.db"
    store = SQLiteStore(str(db_path))
    repo_id = store.ensure_repository_row(tmp_path)

    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("doc\n" * 12, encoding="utf-8")
    second.write_text("doc\n" * 12, encoding="utf-8")

    for file_path, content_hash in ((first, "first-hash"), (second, "second-hash")):
        file_id = store.store_file(
            repo_id,
            path=file_path,
            relative_path=file_path.name,
            language="markdown",
            size=file_path.stat().st_size,
            content_hash=content_hash,
        )
        for idx in range(1, 5):
            symbol_id = store.store_symbol(
                file_id=file_id,
                name=f"{file_path.stem}_{idx}",
                kind="paragraph",
                line_start=idx,
                line_end=idx,
            )
            store.store_chunk(
                file_id=file_id,
                content=f"{file_path.stem} paragraph {idx}",
                content_start=0,
                content_end=len(f"{file_path.stem} paragraph {idx}"),
                line_start=idx,
                line_end=idx,
                chunk_id=f"{file_path.stem}-chunk-{idx}",
                node_id=f"{file_path.stem}-node-{idx}",
                treesitter_file_id=f"{file_path.stem}-tree-{idx}",
                symbol_id=symbol_id,
                language="markdown",
                node_type="paragraph",
            )

    writer = ComprehensiveChunkWriter(
        db_path=str(db_path),
        qdrant_client=None,
        summarization_config={"base_url": "http://ai:8002/v1", "model_name": "chat"},
    )

    async def _timeout_first_file(**kwargs):
        return SummaryGenerationResult(
            chunks_attempted=1,
            summaries_written=0,
            authoritative_chunks=0,
            missing_chunk_ids=[f"first-chunk-{idx}" for idx in range(1, 5)],
            files_attempted=1,
            files_summarized=0,
            remaining_chunks=4,
            scope_drained=False,
            blocked_call_reason="timeout",
            blocked_call_file_path=kwargs["file_path"],
            blocked_call_chunk_ids=["first-chunk-1"],
            blocked_call_timeout_seconds=30.0,
        )

    monkeypatch.setattr(writer, "summarize_file_chunks", _timeout_first_file)

    result = await writer.process_scope(limit=64, target_paths=[first, second], max_batches=1)

    assert result.summaries_written == 0
    assert result.chunks_attempted == 4
    assert result.remaining_chunks == 8
    assert result.scope_drained is False
    assert result.blocked_call_reason == "timeout"
    assert result.blocked_call_file_path == str(first)
    assert result.blocked_call_chunk_ids == ("first-chunk-1",)
    assert result.blocked_call_timeout_seconds == 30.0


@pytest.mark.parametrize("posture", ["standalone_local", "fleet_local", "lexical_only", "invalid"])
@pytest.mark.parametrize("surface", ["chunk", "file"])
@pytest.mark.parametrize("configured_endpoint", [False, True])
@pytest.mark.asyncio
async def test_explicit_profiles_do_not_leak_summary_egress(
    tmp_path, monkeypatch, posture, surface, configured_endpoint
):
    import baml_sdk

    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", posture)
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    for key in ("CEREBRAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "synthetic-key")
    calls = []

    async def sample(**kwargs):
        calls.append("sampling")
        return SimpleNamespace(content=SimpleNamespace(text="Unexpected summary"), model="fixture")

    async def commercial(*args, **kwargs):
        calls.append("commercial")
        return "Unexpected summary"

    async def baml_chunk(**kwargs):
        calls.append("baml")
        return SimpleNamespace(summary="Unexpected summary")

    async def baml_file(**kwargs):
        calls.append("baml")
        return SimpleNamespace(
            summaries=[SimpleNamespace(chunk_id="policy-chunk", summary="Unexpected summary")]
        )

    async def local_failure(*args, **kwargs):
        calls.append("local")
        raise RuntimeError("Synthetic local endpoint unavailable")

    monkeypatch.setattr(baml_sdk, "SummarizeChunkAlone", baml_chunk)
    monkeypatch.setattr(baml_sdk, "SummarizeFileChunks", baml_file)
    db = tmp_path / "policy.db"
    store, file_id = _seed_chunk_summary_tables(db, tmp_path)
    content = "def alpha():\n    return 1\n"
    _store_chunk(
        store,
        file_id=file_id,
        chunk_id="policy-chunk",
        content=content,
        line_start=1,
        line_end=2,
        symbol="alpha",
    )
    session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=SimpleNamespace())),
        create_message=sample,
    )
    cfg = (
        {"base_url": "http://127.0.0.1:9/v1", "model_name": "fixture"}
        if configured_endpoint
        else {}
    )
    writer = (ChunkWriter if surface == "chunk" else FileBatchSummarizer)(
        str(db), None, session=session, summarization_config=cfg
    )
    monkeypatch.setattr(writer, "_call_profile_api", local_failure)
    for method in ("_call_cerebras_api", "_call_anthropic_api", "_call_openai_api"):
        monkeypatch.setattr(writer, method, commercial)
    try:
        if surface == "chunk":
            result = await writer.summarize_chunk(
                "policy-chunk", file_id, 1, 2, "alpha", content, language="python"
            )
            assert result is None
        else:
            result = await writer.summarize_file_chunks(
                file_id,
                "sample.py",
                content,
                [
                    {
                        "chunk_id": "policy-chunk",
                        "content": content,
                        "line_start": 1,
                        "line_end": 2,
                        "language": "python",
                        "node_type": "function_definition",
                    }
                ],
            )
            assert result.summaries_written == 0
            assert result.missing_chunk_ids == ("policy-chunk",)
        assert not (set(calls) - {"local"}), calls
        if posture in {"lexical_only", "invalid"} or not configured_endpoint:
            assert calls == []
        else:
            assert "local" in calls
    finally:
        if writer._sqlite_store is not None:
            writer._sqlite_store.close()
        store.close()


@pytest.mark.parametrize("during_probe", [False, True])
@pytest.mark.asyncio
async def test_lexical_policy_blocks_profile_client_construction(
    tmp_path, monkeypatch, during_probe
):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local" if during_probe else "lexical_only")
    constructed = []

    def unexpected_client(**kwargs):
        constructed.append(True)
        raise AssertionError("Provider constructor must not be called")

    monkeypatch.setattr("openai.AsyncOpenAI", unexpected_client)
    writer = ChunkWriter(
        str(tmp_path / "unused.db"),
        None,
        summarization_config={"base_url": "http://127.0.0.1:9/v1"},
    )

    def revoke_during_probe():
        assert during_probe
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
        return EnrichmentModelResolution("chat", "chat", "configured")

    monkeypatch.setattr(writer, "_resolve_effective_profile_model", revoke_during_probe)
    with pytest.raises(RuntimeError, match="Deployment policy"):
        await writer._call_profile_api("synthetic system", "synthetic input")
    assert constructed == []


@pytest.mark.asyncio
async def test_local_policy_blocks_actual_baml_batch_construction(tmp_path, monkeypatch):
    import baml_sdk

    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    calls = []

    async def unexpected_batch(**kwargs):
        calls.append(True)
        return SimpleNamespace(summaries=[])

    monkeypatch.setattr(baml_sdk, "SummarizeFileChunks", unexpected_batch)
    writer = FileBatchSummarizer(str(tmp_path / "unused.db"), None)
    with pytest.raises(RuntimeError, match="Deployment policy"):
        await writer._call_batch_api(1, "sample.py", "pass", [], {})
    assert calls == []


@pytest.mark.parametrize("key", [None, "", " ", "\n"])
@pytest.mark.parametrize("fallback", ["direct", "sampling"])
async def test_keyless_baml_batch_is_refused_before_any_request_and_falls_back(
    tmp_path, monkeypatch, key, fallback
):
    """Another route can admit the file, but its source must not go out with an empty key."""
    import baml_sdk

    if key is not None:
        monkeypatch.setenv("CEREBRAS_API_KEY", key)
    baml, sent = [], []

    def built(*args, **kwargs):
        baml.append(True)
        raise RuntimeError("A keyless BAML request must not be built")

    monkeypatch.setattr("mcp_server.indexing.summarization._cerebras_client", built)
    for name in ("ChunkInput", "SummarizeFileChunks", "SummarizeChunkAlone"):
        monkeypatch.setattr(baml_sdk, name, built)

    async def openai(system, prompt):
        sent.append("direct")
        return "Synthetic summary."

    async def sample(**kwargs):
        sent.append("sampling")
        return SimpleNamespace(content=SimpleNamespace(text="Synthetic summary."), model="m")

    session = None
    if fallback == "direct":
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-key")
    else:
        session = SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=SimpleNamespace())),
            create_message=sample,
        )
    store, file_id = _seed_chunk_summary_tables(tmp_path / "keyless.db", tmp_path)
    writer = FileBatchSummarizer(str(tmp_path / "keyless.db"), None, session=session)
    monkeypatch.setattr(writer, "_call_openai_api", openai)
    chunks = [
        {"chunk_id": f"chunk-{i}", "content": "pass", "line_start": i, "line_end": i}
        for i in (1, 2)
    ]

    with pytest.raises(RuntimeError, match="CEREBRAS_API_KEY"):
        await writer._call_batch_api(file_id, "sample.py", "pass", chunks, {})
    result = await writer.summarize_file_chunks(file_id, "sample.py", "pass", chunks, persist=False)
    assert baml == [] and sent == [fallback] * 2
    # Stop once the fallback has sent the first chunk.
    sent.clear()
    cancelled = await writer.summarize_file_chunks(
        file_id, "sample.py", "pass", chunks, persist=False, cancel_check=lambda: bool(sent)
    )
    store.close()

    assert baml == [] and sent == [fallback]
    assert [(s.chunk_id, s.origin) for s in result.summaries] == [
        ("chunk-1", fallback),
        ("chunk-2", fallback),
    ]
    # Only sampling is counted here. The refused batch never is.
    assert result.work.generation_calls == (2 if fallback == "sampling" else 0)
    assert result.work.fallback_reasons == {"batch_failure": 2}
    assert cancelled.cancelled and [s.chunk_id for s in cancelled.summaries] == ["chunk-1"]


@pytest.fixture
def profile_requests(monkeypatch):
    """Record the key and source of each OpenAI-compatible request instead of sending it."""
    sent = []

    class Client:
        def __init__(self, *, api_key, **_kwargs):
            self.api_key, self.chat = api_key, SimpleNamespace(completions=self)

        async def create(self, *, messages, **_kwargs):
            sent.append((self.api_key, messages[-1]["content"]))
            message = SimpleNamespace(content="Synthetic summary.")
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

        async def close(self):
            pass

    monkeypatch.setattr("openai.AsyncOpenAI", Client)
    return sent


def _profile_writer(tmp_path, base_url, **kwargs):
    config = {"base_url": base_url, "model_name": "m", "api_key_env": "PROFILE_KEY"}
    writer = FileBatchSummarizer(
        str(tmp_path / "profile.db"), None, summarization_config=config, **kwargs
    )
    writer._profile_model_resolution = EnrichmentModelResolution("m", "m", "configured")
    return writer


@pytest.mark.parametrize("key", [None, "", " ", "vllm-local", "local", "your-key"])
@pytest.mark.parametrize("base_url", ["https://api.openai.com/v1", "https://llm.example.com/v1"])
async def test_hosted_profile_without_a_real_key_never_receives_source(
    tmp_path, monkeypatch, profile_requests, caplog, base_url, key
):
    from mcp_server.cli.tool_handlers import _summary_unavailable

    if key is not None:
        monkeypatch.setenv("PROFILE_KEY", key)
    writer = _profile_writer(tmp_path, base_url)
    resolution, writer._profile_model_resolution = writer._profile_model_resolution, None

    def unexpected_probe(**kwargs):
        raise AssertionError("A refused endpoint must not be probed for its model")

    monkeypatch.setattr(writer, "_resolve_effective_profile_model", unexpected_probe)
    chunk = {"chunk_id": "c", "content": "SOURCE", "line_start": 1, "line_end": 1}

    with pytest.raises(RuntimeError, match="^Set PROFILE_KEY to "):
        await writer._call_profile_api("system", "SOURCE")
    assert await writer._call_direct_api("system", "SOURCE") == (None, None)
    store, file_id = _seed_chunk_summary_tables(tmp_path / "profile.db", tmp_path)
    result = await writer.summarize_file_chunks(
        file_id, "a.py", "SOURCE", [chunk], persist=False, cancel_check=lambda: False
    )
    store.close()

    assert profile_requests == [] and result.summaries == ()
    assert not writer.can_summarize()
    # The reason is logged once, not once per chunk.
    assert caplog.text.count("Set PROFILE_KEY to ") == 1
    details = json.loads(_summary_unavailable(writer)[0].text)["details"]
    assert "Set PROFILE_KEY to " in details

    # Rotating in a real key turns the route back on.
    monkeypatch.setenv("PROFILE_KEY", "synthetic-key")
    writer._profile_model_resolution = resolution
    assert writer.can_summarize()
    assert await writer._call_direct_api("system", "SOURCE") == ("Synthetic summary.", "m")
    assert profile_requests == [("synthetic-key", "SOURCE")]


_OWN_SERVER = "https://llm.example.com/v1"


@pytest.fixture
def every_provider(monkeypatch, profile_requests):
    """Record which provider receives source, on every route but the profile endpoint."""
    import httpx

    sent = []

    def baml(name):
        async def send(**kwargs):
            sent.append(name)
            chunks = kwargs.get("chunks") or []
            return SimpleNamespace(
                summary="Synthetic summary.",
                summaries=[
                    SimpleNamespace(chunk_id=c.chunk_id, summary="Synthetic summary.")
                    for c in chunks
                ],
            )

        return send

    @contextlib.asynccontextmanager
    async def client(_key):
        yield None

    async def post(_client, url, **kwargs):
        sent.append("anthropic")
        body = {"content": [{"text": "Synthetic summary."}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    async def sample(**kwargs):
        sent.append("sampling")
        return SimpleNamespace(content=SimpleNamespace(text="Synthetic summary."), model="m")

    monkeypatch.setattr("mcp_server.indexing.summarization._cerebras_client", client)
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", baml("cerebras"))
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", baml("cerebras"))
    monkeypatch.setattr("httpx.AsyncClient.post", post)
    session = SimpleNamespace(
        client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=SimpleNamespace())),
        create_message=sample,
    )
    return session, lambda: sent + ["openai" for _ in profile_requests]


async def _summarize_both_ways(writer, tmp_path):
    """Send one chunk down the file path and one down the single-chunk path."""
    store, file_id = _seed_chunk_summary_tables(tmp_path / "profile.db", tmp_path)
    store.close()
    chunk = {"chunk_id": "c", "content": "SOURCE", "line_start": 1, "line_end": 1}
    await writer.summarize_file_chunks(file_id, "a.py", "SOURCE", [chunk], persist=False)
    await writer.summarize_chunk(
        chunk_hash="single",
        file_id=file_id,
        chunk_start=1,
        chunk_end=1,
        symbol="s",
        content="SOURCE",
        language="python",
        is_authoritative=False,
    )


@pytest.mark.parametrize("key", [None, "vllm-local"])
@pytest.mark.parametrize("other", ["ANTHROPIC", "OPENAI", "CEREBRAS", "sampling"])
async def test_refusing_your_own_server_never_picks_another_provider(
    tmp_path, monkeypatch, every_provider, caplog, other, key
):
    session, sent = every_provider
    if key:
        monkeypatch.setenv("PROFILE_KEY", key)
    if other != "sampling":
        monkeypatch.setenv(f"{other}_API_KEY", "synthetic-key")
    writer = _profile_writer(
        tmp_path, _OWN_SERVER, session=session if other == "sampling" else None
    )

    await _summarize_both_ways(writer, tmp_path)

    assert sent() == []
    assert not writer.can_summarize()
    assert (writer.refusal() or "").startswith("Set PROFILE_KEY to ")
    assert "llm.example.com is not known to be private, so nothing was sent to it" in caplog.text


async def test_refusing_your_own_server_never_starts_the_cerebras_batch(
    tmp_path, monkeypatch, every_provider
):
    _, sent = every_provider
    monkeypatch.setenv("CEREBRAS_API_KEY", "synthetic-key")
    chunks = [{"chunk_id": "c", "content": "SOURCE"}]
    writer = _profile_writer(tmp_path, _OWN_SERVER)
    with pytest.raises(RuntimeError, match="^Set PROFILE_KEY to "):
        await writer._call_batch_api(1, "a.py", "SOURCE", chunks, {})
    assert sent() == []


@pytest.mark.parametrize("url", ["https://b\u00fccher.example/v1", "llm.example.com/v1"])
async def test_an_address_we_cannot_judge_never_picks_another_provider(
    tmp_path, monkeypatch, every_provider, url
):
    """Refused like a hosted API, but not known to be one."""
    _, sent = every_provider
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    writer = _profile_writer(tmp_path, url)
    await _summarize_both_ways(writer, tmp_path)
    assert sent() == [] and not writer.can_summarize()


async def test_a_key_lost_during_the_model_probe_never_picks_another_provider(
    tmp_path, monkeypatch, every_provider
):
    _, sent = every_provider
    monkeypatch.setenv("PROFILE_KEY", "synthetic-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    writer = _profile_writer(tmp_path, _OWN_SERVER)

    async def lose_the_key(_cancel_check):
        monkeypatch.delenv("PROFILE_KEY")
        return False

    monkeypatch.setattr(writer, "_profile_stop_after_resolution", lose_the_key)
    assert await writer._call_direct_api("system", "SOURCE") == (None, None)
    assert sent() == []


async def test_refusing_your_own_openai_base_url_never_picks_client_sampling(
    tmp_path, monkeypatch, every_provider
):
    session, sent = every_provider
    monkeypatch.setenv("OPENAI_API_KEY", "vllm-local")
    monkeypatch.setenv("OPENAI_BASE_URL", _OWN_SERVER)
    writer = FileBatchSummarizer(str(tmp_path / "profile.db"), None, session=session)

    await _summarize_both_ways(writer, tmp_path)

    assert sent() == [] and not writer.can_summarize()
    assert (writer.refusal() or "").startswith("Set OPENAI_API_KEY to ")
    # An unset key never chose that server, and a hosted one could not have answered.
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
        with monkeypatch.context() as patch:
            patch.delenv(name)
            assert writer.can_summarize()


@pytest.mark.parametrize(
    "url",
    ["https://api.openai.com/v1", "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"],
)
async def test_refused_hosted_profile_still_falls_back(tmp_path, monkeypatch, every_provider, url):
    """Such a request could never succeed, so the next provider was always used."""
    _, sent = every_provider
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    writer = _profile_writer(tmp_path, url)
    await _summarize_both_ways(writer, tmp_path)
    assert sent() == ["anthropic", "anthropic"] and writer.can_summarize()


async def test_your_own_server_that_fails_still_falls_back(tmp_path, monkeypatch, every_provider):
    _, sent = every_provider
    monkeypatch.setenv("PROFILE_KEY", "synthetic-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-key")
    writer = _profile_writer(tmp_path, _OWN_SERVER)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("Synthetic outage")

    monkeypatch.setattr(writer, "_call_profile_api", unavailable)
    await _summarize_both_ways(writer, tmp_path)
    assert sent() == ["anthropic", "anthropic"]


@pytest.mark.parametrize("key", [None, "", " "])
@pytest.mark.parametrize(
    "base_url, profile",
    [
        ("http://ai:8002/v1", None),
        ("http://100.100.1.2:8002/v1", None),
        ("https://llm.example.com/v1", "fleet_local"),
    ],
)
async def test_self_hosted_profile_still_needs_no_key(
    tmp_path, monkeypatch, profile_requests, base_url, profile, key
):
    if profile:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    if key is not None:
        monkeypatch.setenv("PROFILE_KEY", key)
    writer = _profile_writer(tmp_path, base_url)

    assert writer.can_summarize()
    assert await writer._call_direct_api("system", "SOURCE") == ("Synthetic summary.", "m")
    assert profile_requests == [("vllm-local", "SOURCE")]


@pytest.mark.parametrize("key", [None, "synthetic-key"])
@pytest.mark.parametrize(
    "profile, advice",
    [
        ("fleet_local", "Set SEMANTIC_ENRICHMENT_BASE_URL to your own server"),
        ("lexical_only", "Set MCP_DEPLOYMENT_PROFILE to "),
    ],
)
async def test_forbidden_profile_endpoint_is_not_told_to_set_a_key(
    tmp_path, monkeypatch, profile_requests, profile, advice, key
):
    """A key would not help: the deployment profile refuses the address itself."""
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", profile)
    if key:
        monkeypatch.setenv("PROFILE_KEY", key)
    writer = _profile_writer(tmp_path, "https://api.openai.com/v1")

    refusal = writer.profile_refusal()
    assert refusal and refusal.startswith(advice) and "PROFILE_KEY" not in refusal
    assert not writer.can_summarize()
    assert await writer._call_direct_api("system", "SOURCE") == (None, None)
    assert profile_requests == []


@pytest.mark.parametrize(
    "key, openai_url, sent",
    [
        (" ", None, []),
        ("vllm-local", None, []),
        ("local", None, []),
        ("vllm-local", "http://127.0.0.1:9/v1", [("vllm-local", "SOURCE")]),
        ("synthetic-key", None, [("synthetic-key", "SOURCE")]),
    ],
)
async def test_last_openai_fallback_needs_a_key_its_server_could_accept(
    tmp_path, monkeypatch, profile_requests, key, openai_url, sent
):
    """A failed local endpoint must not turn its placeholder key into a hosted request."""
    monkeypatch.setenv("OPENAI_API_KEY", key)
    if openai_url:
        monkeypatch.setenv("OPENAI_BASE_URL", openai_url)
    writer = _profile_writer(tmp_path, "http://ai:8002/v1")

    async def unavailable(*args, **kwargs):
        raise RuntimeError("Synthetic local endpoint unavailable")

    monkeypatch.setattr(writer, "_call_profile_api", unavailable)
    text, _ = await writer._call_direct_api("system", "SOURCE")

    assert profile_requests == sent
    assert text == ("Synthetic summary." if sent else None)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.asyncio
async def test_permitted_commercial_summary_fallback_remains_available(
    tmp_path, monkeypatch, explicit
):
    if explicit:
        monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
        monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    else:
        monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("CEREBRAS_API_KEY", "synthetic-key")
    calls = []

    async def allowed(*args):
        calls.append(True)
        return "Synthetic summary"

    writer = ChunkWriter(str(tmp_path / "unused.db"), None)
    monkeypatch.setattr(writer, "_call_cerebras_api", allowed)
    assert await writer._call_direct_api("synthetic", "synthetic") == ("Synthetic summary", None)
    assert calls == [True]


# --- Stop checks before every outbound summary call (#121, PR #157) ---


_CHUNK_ROUTES = ["profile", "baml", "direct", "sampling"]
_CHUNK_PROVENANCE = {
    "profile": ("openai_compatible", "profile-model", "profile_single"),
    "baml": ("cerebras", "gpt-oss-120b", "baml_single"),
    "direct": ("cerebras", "llama3.1-8b", "direct"),
    "sampling": ("mcp_sampling", "sampling-model", "sampling"),
}


def _chunk_route_fixture(tmp_path, monkeypatch, outcomes, *, base_url=True, on_call=None):
    """A writer with every route available. ``outcomes`` maps a route to its text or error."""
    from mcp_server.indexing.summarization import _dispatch_provider

    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("CEREBRAS_API_KEY", "dummy-offline")
    store, file_id = _seed_chunk_summary_tables(tmp_path / "routes.db", tmp_path)
    store.close()
    calls: list[tuple[str, str]] = []

    def answer(route, prompt):
        calls.append((route, prompt))
        if on_call is not None:
            on_call(route)
        outcome = outcomes.get(route, RuntimeError(f"{route} unavailable"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def profile(_system, prompt):
        return answer("profile", prompt), "profile-model"

    async def direct(_system, prompt):
        return answer("direct", prompt)

    async def baml(**kwargs):
        return SimpleNamespace(summary=answer("baml", kwargs["file_context"]))

    async def sample(*, messages, **_kwargs):
        text = answer("sampling", messages[0].content.text)
        return SimpleNamespace(content=SimpleNamespace(text=text), model="sampling-model")

    writer = ChunkWriter(
        db_path=str(tmp_path / "routes.db"),
        qdrant_client=None,
        session=SimpleNamespace(
            client_params=SimpleNamespace(capabilities=SimpleNamespace(sampling=object())),
            create_message=sample,
        ),
        summarization_config=(
            {"base_url": "http://127.0.0.1:9/v1", "model_name": "chat", "profile_id": "fixture"}
            if base_url
            else {}
        ),
    )
    writer._profile_model_resolution = EnrichmentModelResolution(
        "chat", "profile-model", "single_served_model", ["profile-model"], True
    )
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", baml)
    monkeypatch.setattr(
        writer, "_call_profile_api", lambda *args: _dispatch_provider(profile, *args)
    )
    monkeypatch.setattr(
        writer, "_call_cerebras_api", lambda *args: _dispatch_provider(direct, *args)
    )

    async def summarize(**kwargs):
        return await writer.summarize_chunk(
            chunk_hash="chunk-route",
            file_id=file_id,
            chunk_start=1,
            chunk_end=2,
            symbol="alpha",
            content="def alpha():\n    return 1\n",
            language="python",
            file_content="FILE_CONTEXT = 1\ndef alpha():\n    return 1\n",
            is_authoritative=True,
            **kwargs,
        )

    def rows():
        with sqlite3.connect(tmp_path / "routes.db") as conn:
            return conn.execute(
                "SELECT summary_text, provider_name, llm_model, audit_metadata FROM chunk_summaries"
            ).fetchall()

    return summarize, calls, rows


@pytest.mark.parametrize("base_url", [True, False])
@pytest.mark.parametrize("unusable", ["error", "blank"])
@pytest.mark.parametrize("winner", [*_CHUNK_ROUTES, None])
@pytest.mark.asyncio
async def test_chunk_routes_try_the_profile_first_and_sampling_last(
    tmp_path, monkeypatch, base_url, unusable, winner
):
    from mcp_server.indexing.summarization import _call_tally

    routes = _CHUNK_ROUTES if base_url else _CHUNK_ROUTES[1:]
    if winner == "profile" and not base_url:
        pytest.skip("no profile endpoint is configured")
    outcomes = {} if unusable == "error" else dict.fromkeys(_CHUNK_ROUTES, "  ")
    if winner:
        outcomes[winner] = "Synthetic summary."
    summarize, calls, rows = _chunk_route_fixture(
        tmp_path, monkeypatch, outcomes, base_url=base_url
    )
    with _call_tally() as tally:
        summary = await summarize()

    expected = routes[: routes.index(winner) + 1] if winner else routes
    assert [route for route, _ in calls] == expected  # each route at most once
    assert tally.work.generation_calls == tally.work.generation_targets == len(expected)
    assert tally.work.generated_targets == int(winner is not None)
    for route, prompt in calls:
        assert ("FILE_CONTEXT" in prompt) == (route != "sampling")
    if winner is None:
        assert summary is None and rows() == []
        return
    assert summary == "Synthetic summary."
    ((text, provider, model, audit),) = rows()
    audit = json.loads(audit)
    assert text == summary
    assert (provider, model, audit["origin"]) == _CHUNK_PROVENANCE[winner]
    assert (audit["provider_name"], audit["llm_model"]) == (provider, model)
    assert bool(audit.get("base_url")) == ("effective_model_name" in audit) == (winner == "profile")


def test_summary_attribution_names_the_endpoint_as_messages_do(tmp_path):
    def recorded(config):
        writer = ChunkWriter(str(tmp_path / "x.db"), None, summarization_config=config)
        return writer._build_summary_audit_metadata(
            model_name="m", provider_name="openai_compatible", origin=None
        )["base_url"]

    assert recorded({"base_url": "http://user:pw@ai:8002/v1?k=pw"}) == "http://ai:8002/v1"
    assert recorded({"base_url": "http://ai:8002/v1"}) == "http://ai:8002/v1"
    assert recorded({}) is None


@pytest.mark.parametrize("change", ["stop", "local_only", "lexical_only"])
@pytest.mark.parametrize("during", _CHUNK_ROUTES[:-1])
@pytest.mark.asyncio
async def test_stop_or_policy_change_during_a_chunk_route_starts_no_later_route(
    tmp_path, monkeypatch, during, change
):
    """Neither a commercial provider nor client sampling starts after a revocation."""
    stop = {"requested": False}

    def revoke(route):
        if route != during:
            return
        if change == "stop":
            stop["requested"] = True
        else:
            posture = "standalone_local" if change == "local_only" else change
            monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", posture)

    summarize, calls, rows = _chunk_route_fixture(
        tmp_path, monkeypatch, {"sampling": "Unexpected summary."}, on_call=revoke
    )
    assert await summarize(cancel_check=lambda: stop["requested"]) is None
    assert [route for route, _ in calls] == _CHUNK_ROUTES[: _CHUNK_ROUTES.index(during) + 1]
    assert rows() == []


@pytest.mark.asyncio
async def test_profile_probe_timeout_does_not_fall_through_to_sampling(tmp_path, monkeypatch):
    from mcp_server.indexing.summarization import _ProbeTimeout

    summarize, calls, rows = _chunk_route_fixture(
        tmp_path, monkeypatch, {"profile": _ProbeTimeout(), "sampling": "Unexpected summary."}
    )
    with pytest.raises(_ProbeTimeout):
        await summarize()
    assert [route for route, _ in calls] == ["profile"]
    assert rows() == []


@pytest.mark.parametrize("stop_set", [True, False])
@pytest.mark.asyncio
async def test_stop_during_profile_recovery_starts_no_next_batch(tmp_path, monkeypatch, stop_set):
    from mcp_server.indexing.summarization import FileTooLargeError

    summarizer = FileBatchSummarizer(
        db_path=str(tmp_path / "unused.db"),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://127.0.0.1:9/v1",
            "model_name": "chat",
            "profile_id": "fixture",
        },
    )
    chunks = [
        {"chunk_id": f"chunk-{i}", "content": f"x = {i}", "line_start": i, "line_end": i}
        for i in range(130)
    ]
    stop = {"requested": False}
    calls: list[list[str]] = []

    async def fake_profile_api(system, prompt, *, max_tokens=150, cancel_check=None):
        del system, max_tokens
        ids = re.findall(r"^chunk_id: (.+)$", prompt, flags=re.MULTILINE)
        calls.append(ids)
        stop["requested"] = True
        payload = {"summaries": [{"chunk_id": cid, "summary": "Synthetic."} for cid in ids]}
        return json.dumps(payload), "chat"

    monkeypatch.setattr(summarizer, "_call_profile_api", fake_profile_api)

    recovered = await summarizer._recover_with_profile_or_topological(
        file_id=1,
        file_path="big.py",
        file_content="",
        chunks=chunks,
        symbol_map={},
        warning_prefix="Large-file fallback",
        error=FileTooLargeError("big.py"),
        retry_profile_batch=True,
        cancel_check=(lambda: stop["requested"]) if stop_set else None,
    )

    if stop_set:
        assert [len(batch) for batch in calls] == [64]  # no second batch started
        assert {summary.chunk_id for summary in recovered} == set(calls[0])
    else:
        assert [len(batch) for batch in calls] == [64, 64, 2]
        assert len(recovered) == 130


@pytest.mark.parametrize("stop_set", [True, False])
@pytest.mark.asyncio
async def test_stop_after_a_failed_probe_neither_probes_again_nor_stores(
    tmp_path, monkeypatch, stop_set
):
    """A stop while a fallback generation runs prevents both probing and storage."""
    from mcp_server.indexing import summarization

    store, file_id = _seed_chunk_summary_tables(tmp_path / "probe.db", tmp_path)
    store.close()
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setenv("CEREBRAS_API_KEY", "dummy-offline")
    stop = {"requested": False}
    probes: list[str] = []

    def fake_resolve(**kwargs):
        probes.append(kwargs["base_url"])
        raise ConnectionError("profile endpoint unavailable")

    async def baml_succeeds_after_stop(**_kwargs):
        stop["requested"] = True  # the stop arrives while BAML is in flight
        return SimpleNamespace(summary="Summary from BAML. It is synthetic.")

    monkeypatch.setattr(summarization, "resolve_enrichment_model", fake_resolve)
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", baml_succeeds_after_stop)
    writer = ChunkWriter(
        db_path=str(tmp_path / "probe.db"),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://127.0.0.1:9/v1",
            "model_name": "chat",
            "profile_id": "fixture",
        },
    )
    monkeypatch.setattr(writer, "_has_sampling_capability", lambda: False)

    summary = await writer.summarize_chunk(
        chunk_hash="chunk-probe",
        file_id=file_id,
        chunk_start=1,
        chunk_end=2,
        symbol="alpha",
        content="def alpha():\n    return 1\n",
        language="python",
        is_authoritative=True,
        cancel_check=(lambda: stop["requested"]) if stop_set else None,
    )

    with sqlite3.connect(tmp_path / "probe.db") as conn:
        row = conn.execute(
            "SELECT llm_model, audit_metadata FROM chunk_summaries WHERE chunk_hash = ?",
            ("chunk-probe",),
        ).fetchone()
    assert probes == ["http://127.0.0.1:9/v1"]
    if stop_set:
        assert summary is None and row is None
    else:
        assert summary == "Summary from BAML. It is synthetic."
        # BAML owns this answer. The failed profile endpoint is not credited.
        assert row[0] == "gpt-oss-120b"
        audit = json.loads(row[1])
        assert audit["provider_name"] == "cerebras"
        assert audit["origin"] == "baml_single"
        assert "effective_model_name" not in audit


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["direct", "batch"])
async def test_stop_during_the_models_probe_starts_no_completion(tmp_path, monkeypatch, path):
    """A stop that arrives while /models is probed must not start the completion."""
    import openai

    from mcp_server.indexing import summarization

    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    stop = {"requested": False}
    completions: list[str] = []

    def resolve_then_stop(**kwargs):
        stop["requested"] = True  # the stop arrives during the probe
        return EnrichmentModelResolution(
            configured_model=kwargs["configured_model"],
            effective_model="served-model",
            resolution_strategy="single_served_model",
            available_models=["served-model"],
        )

    class _Completions:
        async def create(self, **kwargs):
            completions.append(kwargs["model"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))])

    class _Client:
        def __init__(self, *args, **kwargs):
            self.chat = SimpleNamespace(completions=_Completions())

        async def close(self):
            return None

    monkeypatch.setattr(summarization, "resolve_enrichment_model", resolve_then_stop)
    monkeypatch.setattr(openai, "AsyncOpenAI", _Client)
    writer = FileBatchSummarizer(
        db_path=str(tmp_path / "probe-stop.db"),
        qdrant_client=None,
        summarization_config={
            "base_url": "http://127.0.0.1:9/v1",
            "model_name": "chat",
            "profile_id": "fixture",
        },
    )

    def cancel_check():
        return stop["requested"]

    if path == "direct":
        text, model = await writer._call_direct_api("system", "prompt", cancel_check=cancel_check)
        assert (text, model) == (None, None)
    else:
        chunks = [{"chunk_id": "c1", "language": "python", "content": "x = 1"}]
        result = await writer._call_profile_batch_api(
            1, "a.py", "x = 1", chunks, {}, cancel_check=cancel_check
        )
        assert result == []
    assert stop["requested"] is True
    assert completions == []
