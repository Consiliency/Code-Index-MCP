"""Text search keeps working when only the semantic part of an index update fails."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import signal
import sqlite3
import subprocess
import tarfile
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import jsonschema
import pytest

from mcp_server import gateway
from mcp_server.artifacts.artifact_download import IndexArtifactDownloader
from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.artifacts.integrity_gate import validate_required_metadata_fields
from mcp_server.artifacts.manifest_v2 import LEXICAL_ONLY_SEMANTIC_PROFILE_HASH
from mcp_server.artifacts.semantic_profiles import EmbeddingServerMismatch
from mcp_server.cli.stdio_runner import _build_tool_list
from mcp_server.cli.tool_handlers import handle_reindex, handle_search_code
from mcp_server.config import settings as settings_module
from mcp_server.config.env_vars import QdrantAuthConfigError, resolve_qdrant_server_api_key
from mcp_server.config.settings import ModelEndpointRefused
from mcp_server.core.path_resolver import PathResolver
from mcp_server.core.redaction import redact_secrets
from mcp_server.core.repo_resolver import (
    RepoResolver,
    RepositoryMutationNeedsRebuild,
    RepositoryMutationOwnerChanged,
    run_repository_mutation,
)
from mcp_server.dispatcher.dispatcher_enhanced import (
    IndexResult,
    IndexResultStatus,
)
from mcp_server.health.repository_readiness import (
    ReadinessClassifier,
    RepositoryReadinessState,
)
from mcp_server.plugins.python_plugin.plugin import Plugin as PythonPlugin
from mcp_server.storage.git_index_manager import RebuildShutdownRequested
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils import embedding_providers, semantic_indexer, semantic_indexer_registry
from mcp_server.utils.semantic_indexer import SemanticIndexer
from mcp_server.watcher import ref_poller
from tests.test_embedding_provenance import _FakeProvenanceProvider, _openai_response
from tests.test_issue_145_rebuild_decisions import _commit_all
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

# The package exports a lock object under the module's own name.
owner_records = importlib.import_module("mcp_server.indexing.lock_registry")
WRITER = "mcp_server.indexing.summarization.ComprehensiveChunkWriter"


@pytest.fixture
def index(runtime, monkeypatch):  # noqa: F811
    """A repository with complete text and vectors, and a log of files embedded since."""
    repo, registry, repo_id, _store, manager = runtime
    # Enough files that one changed file stays an incremental update.
    for number in range(8):
        (repo / f"pad{number}.py").write_text(f"def pad{number}():\n    return {number}\n")
    _commit_all(repo, "padding")
    _build_semantic_fixture(runtime, monkeypatch)
    written: list[str] = []
    store_embeddings = SemanticIndexer._store_file_embeddings

    def record(self, path, prep, embeds):
        stored = store_embeddings(self, path, prep, embeds)
        written.append(prep["relative_path"])
        return stored

    monkeypatch.setattr(SemanticIndexer, "_store_file_embeddings", record)
    return SimpleNamespace(
        repo=repo, registry=registry, repo_id=repo_id, manager=manager, written=written
    )


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _add(index, name):
    (index.repo / f"{name}.py").write_text(f"def {name}_marker():\n    return '{name}'\n")
    return _commit_all(index.repo, f"add {name}")


def _search(index, query, *, semantic=False, repo=None):
    blocks = asyncio.run(
        handle_search_code(
            arguments={
                "query": query,
                "repository": str(repo or index.repo),
                "semantic": semantic,
            },
            dispatcher=index.manager.dispatcher,
            repo_resolver=RepoResolver(index.registry, index.manager.store_registry),
        )
    )
    return json.loads(blocks[0].text)


def _finds(index, name, *, query=None, repo=None):
    found = _search(index, query or f"{name}_marker", repo=repo)
    return f"{name}.py" in json.dumps(found)


def _semantic(index, repo_id=None):
    ctx = index.manager._resolve_ctx(repo_id or index.repo_id)
    return ReadinessClassifier.classify_semantic_registered(ctx.registry_entry, ctx.sqlite_store)


def _state(index):
    return ReadinessClassifier.classify_registered(index.registry.get(index.repo_id)).state


def _stand_in_down(*_args, **_kwargs):
    raise RuntimeError("stand-in provider is down")


async def _no_summaries(_self, **_kwargs):
    return SimpleNamespace(
        summaries_written=0,
        chunks_attempted=0,
        authoritative_chunks=0,
        missing_chunk_ids=[],
        files_attempted=0,
        files_summarized=0,
    )


def _break_semantics(patch, kind):
    if kind == "embedding":
        patch.setattr(SemanticIndexer, "_embed_texts", _stand_in_down)
    elif kind == "one_file":
        working = SemanticIndexer._store_file_embeddings

        def fail_zebra(self, path, prep, embeds):
            if prep["relative_path"] == "zebra.py":
                _stand_in_down()
            return working(self, path, prep, embeds)

        patch.setattr(SemanticIndexer, "_store_file_embeddings", fail_zebra)
    elif kind == "summaries":
        patch.setattr(f"{WRITER}.process_scope", _no_summaries)
    else:

        def deadline(*_args, **_kwargs):
            raise TimeoutError("stand-in deadline")

        patch.setattr(SemanticIndexer, "index_files_batch", deadline)


@pytest.mark.parametrize("kind", ["embedding", "one_file", "summaries", "timeout"])
def test_update_publishes_text_and_the_next_sync_repairs_only_the_gap(index, monkeypatch, kind):
    head = _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, kind)
        result = index.manager.sync_repository_index(index.repo_id)

    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete["error"]
    info = index.registry.get(index.repo_id)
    assert info.last_indexed_commit == head
    assert info.staleness_reason is None
    assert _finds(index, "zebra")

    # Semantic search says it is not ready, and why.
    readiness = _semantic(index)
    assert not readiness.ready
    assert readiness.evidence["last_failure"]["error"] == result.semantic_incomplete["error"]
    refused = _search(index, "zebra", semantic=True)
    assert refused["code"] == "semantic_not_ready", refused
    assert "did not finish" in refused["remediation"]

    # One automatic sync per file event must not call the provider again.
    index.written.clear()
    automatic = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert automatic.action == "up_to_date"
    assert automatic.semantic_incomplete["error"] == result.semantic_incomplete["error"]
    assert index.written == []

    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.action == "incremental_update", repaired.error
    assert repaired.semantic_incomplete is None
    assert index.written == ["zebra.py"]
    assert _semantic(index).ready
    assert index.manager.sync_repository_index(index.repo_id).action == "up_to_date"


@pytest.mark.parametrize("fault", [None, "embedding"])
def test_overtaken_semantic_query_embeds_its_text_once(index, monkeypatch, fault):
    """The second run asks the new collection with the vector of the first one."""
    dispatcher = index.manager.dispatcher
    search, embed = dispatcher.search, _FakeProvenanceProvider.embed_with_provenance
    first_collection = _semantic(index).collection_name
    embedded = []

    def count(self, texts, input_type="document"):
        if input_type == "query":
            embedded.append(list(texts))
            if fault:
                raise RuntimeError("stand-in provider is down")
        return embed(self, texts, input_type)

    def overtaken(ctx, *args, **kwargs):
        try:
            yield from list(search(ctx, *args, **kwargs))
        finally:
            if not (index.repo / "zebra.py").exists():
                _add(index, "zebra")
                result = index.manager.sync_repository_index(index.repo_id)
                assert result.action == "incremental_update", result.error

    monkeypatch.setattr(_FakeProvenanceProvider, "embed_with_provenance", count)
    monkeypatch.setattr(dispatcher, "search", overtaken)
    answer = _search(index, "zebra", semantic=True)

    assert len(embedded) == 1
    if fault:  # The call may have been paid for, and there is no vector to keep.
        assert answer["code"] == "index_unavailable"
        assert answer["readiness"]["state"] == "ready"
        return
    assert "zebra.py" in json.dumps(answer["results"])
    current = _semantic(index).collection_name
    assert answer["semantic_collection_name"] == current != first_collection


@pytest.mark.parametrize("change", [None, "address", "environment", "model"])
def test_overtaken_semantic_query_embeds_again_only_for_another_model(index, monkeypatch, change):
    """Loading the same configuration anew keeps the vector; another server or model does not."""
    settings = semantic_indexer_registry.get_settings()
    dispatcher = index.manager.dispatcher
    search, asked = dispatcher.search, []

    def configure(**metadata):
        profiles = json.loads(settings.semantic_profiles_json)
        profiles["fixture"]["model_name"] = metadata.pop("model", "srv-model")
        profiles["fixture"]["build_metadata"].update(metadata)
        settings.semantic_profiles_json = json.dumps(profiles)

    def embed(self, texts, input_type="document"):
        if input_type == "query":
            asked.append((str(self.client.base_url), self.model_name))
        return _openai_response(list(texts), input_type, served_model=self.model_name)

    def overtaken(ctx, *args, **kwargs):
        yield from list(search(ctx, *args, **kwargs))
        if not (index.repo / "zebra.py").exists():
            _add(index, "zebra")
            if change == "address":
                configure(openai_api_base="http://127.0.0.1:2/v1")
            elif change == "environment":
                monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:2/v1")
            elif change == "model":
                configure(model="other-model")
            result = index.manager.rebuild_repository_index(index.repo_id)
            assert result.action == "full_index", result.error

    # The real provider, which knows its address. Only its request is replaced.
    monkeypatch.setattr(
        semantic_indexer, "create_embedding_provider", embedding_providers.create_embedding_provider
    )
    provider = embedding_providers.OpenAICompatibleEmbeddingProvider
    monkeypatch.setattr(provider, "embed_with_provenance", embed)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:1/v1")
    dispatcher._semantic_registry.evict(index.repo_id)
    monkeypatch.setattr(dispatcher, "search", overtaken)

    answer = _search(index, "zebra", semantic=True)

    assert "zebra.py" in json.dumps(answer["results"])
    first = ("http://127.0.0.1:1/v1/", "srv-model")
    second = {
        None: [],
        "address": [("http://127.0.0.1:2/v1/", "srv-model")],
        "environment": [("http://127.0.0.1:2/v1/", "srv-model")],
        "model": [("http://127.0.0.1:1/v1/", "other-model")],
    }
    assert asked == [first, *second[change]]


def test_quiet_repository_is_repaired_by_the_ref_poller(index, monkeypatch):
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        index.manager.sync_repository_index(index.repo_id)
    now = [1000.0]
    monkeypatch.setattr(ref_poller, "time", SimpleNamespace(monotonic=lambda: now[0]))
    resolver = SimpleNamespace(classify=lambda _path: None)
    poller = ref_poller.RefPoller(index.registry, index.manager, None, resolver)

    index.written.clear()
    poller._poll_one(index.registry.get(index.repo_id))
    assert index.written == []
    now[0] += 300
    poller._poll_one(index.registry.get(index.repo_id))

    assert index.written == ["zebra.py"]
    assert _semantic(index).ready


@pytest.mark.parametrize("fault", ["settings", "lost_collection"])
def test_ref_poller_keeps_trying_until_the_cause_is_repaired(index, monkeypatch, tmp_path, fault):
    _publish_with_a_gap(index, monkeypatch, "zebra")
    if fault == "lost_collection":
        with _published_indexer(index) as published:
            published.qdrant.delete_collection(published.collection)
    before = index.registry.get(index.repo_id).index_generation
    now = [1000.0]
    monkeypatch.setattr(ref_poller, "time", SimpleNamespace(monotonic=lambda: now[0]))
    resolver = SimpleNamespace(classify=lambda _path: None)
    poller = ref_poller.RefPoller(index.registry, index.manager, None, resolver)
    index.written.clear()

    def poll(seconds):
        now[0] += seconds
        poller._poll_one(index.registry.get(index.repo_id))

    poll(0)
    with monkeypatch.context() as patch:
        if fault == "settings":
            _unusable_settings(patch, "json", tmp_path)
        else:
            _break_semantics(patch, "embedding")
        poll(300)
        poll(900)
    assert poller._semantic_retries[index.repo_id][1] == 2
    info = index.registry.get(index.repo_id)
    assert (info.index_generation, info.staleness_reason) == (before, None)
    assert index.written == []

    poll(3600)
    assert "zebra.py" in index.written
    # Vectors that are gone are embedded again without an operator, too.
    assert ("hello.py" in index.written) is (fault == "lost_collection")
    assert _semantic(index).ready


def test_work_that_ended_a_process_is_not_retried_automatically(index, monkeypatch):
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        index.manager.sync_repository_index(index.repo_id)
    assert index.manager.semantic_retry_wanted(index.registry.get(index.repo_id))

    # An automatic retry hangs until the process ends; another process takes over.
    _die_during_build(index, monkeypatch, semantic=True, indexed=True)
    assert not index.manager.semantic_retry_wanted(index.registry.get(index.repo_id))
    index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    info = index.registry.get(index.repo_id)
    assert info.staleness_reason is None
    assert not index.manager.semantic_retry_wanted(info)
    index.written.clear()
    automatic = index.manager.sync_repository_index(
        index.repo_id, require_auto_sync=True, retry_semantics=True
    )
    assert automatic.action == "up_to_date" and index.written == []

    # An operator still can.
    index.manager.sync_repository_index(index.repo_id)
    assert index.written == ["zebra.py"]


def test_next_commit_also_repairs_the_gap(index, monkeypatch):
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        index.manager.sync_repository_index(index.repo_id)
    _add(index, "okapi")
    index.written.clear()

    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)

    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete is None
    assert sorted(index.written) == ["okapi.py", "zebra.py"]
    assert _semantic(index).ready


def test_first_build_without_a_model_provider_publishes_text(index, monkeypatch):
    second = index.repo.parent / "second"
    second.mkdir()
    for command in (["init", "-b", "main"], ["config", "user.email", "t@example.com"]):
        _git(second, *command)
    _git(second, "config", "user.name", "Test")
    (second / ".git" / "info" / "exclude").write_text("/.mcp-index/\n")
    (second / "zebra.py").write_text("def zebra_marker():\n    return 'zebra'\n")
    _commit_all(second, "first commit")
    second_id = index.registry.register_repository(str(second))

    with monkeypatch.context() as patch:
        _break_semantics(patch, "summaries")
        result = index.manager.sync_repository_index(second_id)

    assert result.action == "full_index", result.error
    assert "Missing authoritative summaries" in result.semantic_incomplete["error"]
    assert _finds(index, "zebra", repo=second)
    assert not _semantic(index, second_id).ready

    repaired = index.manager.sync_repository_index(second_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert _semantic(index, second_id).ready


def test_full_rebuild_publishes_text(index, monkeypatch):
    head = _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        result = index.manager.rebuild_repository_index(index.repo_id)
    assert result.action == "full_index", result.error
    assert result.semantic_incomplete
    assert index.registry.get(index.repo_id).last_indexed_commit == head
    assert _finds(index, "zebra")
    assert not _semantic(index).ready


def _unusable_settings(patch, kind, tmp_path):
    """Damage the semantic settings of the fixture; returns what the message must name."""
    settings = settings_module.get_settings()
    if kind == "summary":
        profiles = json.loads(settings.semantic_profiles_json)
        profiles["fixture"]["build_metadata"] = ["not", "a", "mapping"]
        patch.setattr(settings, "semantic_profiles_json", json.dumps(profiles))
        return "SEMANTIC_PROFILES_JSON"
    if kind == "default":
        patch.setattr(settings, "semantic_default_profile", "private-name")
        return "check SEMANTIC_DEFAULT_PROFILE and SEMANTIC_PROFILES_JSON"
    if kind == "json":
        patch.setattr(settings, "semantic_profiles_json", '{"api_key": "private-value"')
        return "SEMANTIC_PROFILES_JSON"
    broken = tmp_path / "private-profiles.yaml"
    broken.write_text("profiles: [private-value\n")
    patch.setattr(settings, "semantic_profiles_json", None)
    patch.setenv("MCP_PROFILES_PATH", str(broken))
    return "MCP_PROFILES_PATH"


def _stored_summaries(index):
    store = index.manager._resolve_ctx(index.repo_id).sqlite_store
    with store._get_connection() as connection:
        return {row[0] for row in connection.execute("SELECT chunk_hash FROM chunk_summaries")}


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("kind", ["file", "json", "summary", "default"])
def test_unusable_semantic_settings_do_not_hold_up_text(
    index, monkeypatch, caplog, tmp_path, kind, full
):
    summaries = _stored_summaries(index)
    assert summaries
    head = _add(index, "zebra")
    with monkeypatch.context() as patch:
        named = _unusable_settings(patch, kind, tmp_path)
        if full:
            result = index.manager.rebuild_repository_index(index.repo_id)
        else:
            result = index.manager.sync_repository_index(index.repo_id)
        assert result.action == ("full_index" if full else "incremental_update"), result.error
        assert index.registry.get(index.repo_id).last_indexed_commit == head
        assert _finds(index, "zebra")
        problem = result.semantic_incomplete
        assert problem["stage"] == "settings"
        assert named in problem["error"]
        assert "private" not in problem["error"]
        # The log names the same settings, and no file that is not read.
        warning = next(text for text in caplog.messages if "Continuing with text only" in text)
        assert (problem["error"] in warning) == (kind != "file")
        assert "code-index-mcp.profiles.yaml" not in warning

        # Nothing is left to index, so another try changes nothing.
        published = index.registry.get(index.repo_id).index_generation
        again = index.manager.sync_repository_index(index.repo_id)
        assert again.action == "up_to_date", again.error
        assert again.semantic_incomplete == problem
        assert index.registry.get(index.repo_id).index_generation == published
        assert _finds(index, "zebra")

    # Summaries cost provider calls, so they outlive the mistake.
    assert summaries <= _stored_summaries(index)
    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert _semantic(index).ready


@pytest.mark.parametrize("text_first", [False, True])
@pytest.mark.parametrize("built_with, kept", [("6", True), ("7", True), ("4", False)])
def test_chunker_upgrade_keeps_only_summaries_of_equal_chunk_ids(
    index, monkeypatch, built_with, kept, text_first
):
    """An index from an older chunker is refused and rebuilt. Chunker 6 and 7 gave the same
    chunk ids as 8, so their summaries still fit and are not paid for again."""
    summaries = _stored_summaries(index)
    assert summaries
    store = index.manager._resolve_ctx(index.repo_id).sqlite_store
    with store._get_connection() as connection:
        store._stamp_scheme(connection, f"treesitter_chunk_id_v{built_with}")
        connection.execute("UPDATE chunk_summaries SET summary_text = 'paid for earlier'")
        connection.execute("UPDATE symbols SET name = 'wrong' WHERE name = 'pad3'")
    # Vectors of another chunker version belong to a collection of their own.
    settings = settings_module.get_settings()
    profiles = json.loads(settings.semantic_profiles_json)
    profiles["fixture"]["chunker_version"] = "treesitter-chunker@new"
    monkeypatch.setattr(settings, "semantic_profiles_json", json.dumps(profiles))
    assert _state(index) is RepositoryReadinessState.SCHEME_MISMATCH
    assert _search(index, "pad3")["safe_fallback"] == "native_search"
    index.written.clear()

    if text_first:
        with monkeypatch.context() as patch:
            patch.setattr(index.manager.dispatcher, "_semantic_enabled", False)
            text = index.manager.sync_repository_index(index.repo_id)
            assert text.action == "full_index", text.error
            assert _finds(index, "pad3", query="pad3")
        assert index.written == []
        result = index.manager.rebuild_repository_index(index.repo_id)
    else:
        result = index.manager.sync_repository_index(index.repo_id)

    assert (result.action, result.semantic_incomplete) == ("full_index", None), result.error
    assert _state(index) is RepositoryReadinessState.READY
    assert _semantic(index).ready
    assert {"hello.py", "pad3.py"} <= set(index.written)
    assert _stored_summaries(index) == summaries
    store = index.manager._resolve_ctx(index.repo_id).sqlite_store
    with store._get_connection() as connection:
        texts = {row[0] for row in connection.execute("SELECT summary_text FROM chunk_summaries")}
        names = {row[0] for row in connection.execute("SELECT name FROM symbols")}
    assert texts == {"paid for earlier" if kept else "Synthetic summary"}
    assert "pad3" in names and "wrong" not in names


def test_text_failure_is_still_refused(index, monkeypatch):
    before = index.registry.get(index.repo_id)
    _add(index, "zebra")

    def broken(_ctx, path, *_args, **_kwargs):
        return IndexResult(IndexResultStatus.ERROR, Path(path), None, None, error="text failed")

    monkeypatch.setattr(index.manager.dispatcher, "index_file", broken)
    result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "failed"
    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason == "partial_index_failure"


def test_shutdown_during_semantic_work_leaves_the_published_index_usable(index, monkeypatch):
    before = index.registry.get(index.repo_id)
    _add(index, "zebra")
    embed = SemanticIndexer._embed_texts

    def stop_service(self, *args, **kwargs):
        index.manager.request_shutdown()
        return embed(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(SemanticIndexer, "_embed_texts", stop_service)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "failed"
    assert "RebuildShutdownRequested" in result.error
    assert result.previous_generation_serving
    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason is None
    # The old text is never presented as current.
    assert _state(index) == RepositoryReadinessState.STALE_COMMIT

    index.manager._shutdown.clear()
    resumed = index.manager.sync_repository_index(index.repo_id)
    assert resumed.action == "incremental_update", resumed.error
    assert resumed.semantic_incomplete is None
    assert _semantic(index).ready


def test_vector_store_outage_keeps_text_current_and_is_repaired_once(index, monkeypatch):
    def outage(*_args, **_kwargs):
        raise ConnectionError("stand-in vector store is down")

    with monkeypatch.context() as patch:
        patch.setattr(index.manager, "_copy_retained_vectors", outage)
        for name in ("zebra", "okapi"):
            _add(index, name)
            result = index.manager.sync_repository_index(index.repo_id)
            assert result.action == "incremental_update", result.error
            assert result.semantic_incomplete["stage"] == "vector_store"
            assert _finds(index, name)

    index.written.clear()
    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    # The lost vectors are embedded again, each file once.
    assert {"hello.py", "pad1.py", "okapi.py", "zebra.py"} <= set(index.written)
    assert len(index.written) == len(set(index.written))
    assert _semantic(index).ready
    assert index.manager.sync_repository_index(index.repo_id).action == "up_to_date"


def _publish_with_a_gap(index, monkeypatch, *names):
    for name in names:
        _add(index, name)
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.semantic_incomplete, result.error
    return index.registry.get(index.repo_id)


def _published_indexer(index):
    # Without the context, as no product code does it, the next sync is refused.
    return index.manager.dispatcher._semantic_registry.lease(
        index.repo_id, ctx=index.manager._resolve_ctx(index.repo_id)
    )


@pytest.mark.parametrize("fault", ["provider", "vector_store", "vector_read", "late_provider"])
def test_failed_retry_keeps_the_published_index(index, monkeypatch, caplog, fault):
    before = _publish_with_a_gap(index, monkeypatch, "zebra")
    with _published_indexer(index) as published:
        provider, client = published.embedding_client, type(published.qdrant)
    retrieve = client.retrieve
    failed_reads = []

    def fail_vector_reads(self, *args, **kwargs):
        if kwargs.get("with_vectors"):
            failed_reads.append(1)
            raise TimeoutError("stand-in read timeout")
        return retrieve(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "provider":
            patch.setattr(provider, "embed_with_provenance", _stand_in_down)
        elif fault == "vector_store":
            patch.setattr("mcp_server.utils.semantic_indexer.QdrantClient", _stand_in_down)
            index.manager.dispatcher._semantic_registry.evict(index.repo_id)
        elif fault == "vector_read":
            patch.setattr(client, "retrieve", fail_vector_reads)
        else:
            patch.setattr(SemanticIndexer, "_embed_texts", _stand_in_down)
        result = index.manager.sync_repository_index(index.repo_id)

    # Text is still current, so this is no failure; the gap is reported.
    assert result.action == "up_to_date", result.error
    expected = {"provider": "embedding", "late_provider": "failed"}.get(fault, "vector_store")
    assert result.semantic_incomplete["stage"] == expected
    assert bool(failed_reads) == (fault == "vector_read")
    # None of these faults means that stored vectors are lost.
    assert "embedding all files again" not in caplog.text
    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason is None
    assert _state(index) == RepositoryReadinessState.READY
    assert _finds(index, "zebra")

    # The vectors that existed were not given up either.
    index.written.clear()
    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert index.written == ["zebra.py"]
    assert _semantic(index).ready


@pytest.mark.parametrize(
    "failure, shown",
    [
        (ModelEndpointRefused("Set PROFILE_KEY to a real key."), "Set PROFILE_KEY to a real key."),
        (RuntimeError("private detail"), "RuntimeError"),
    ],
)
def test_failed_repair_explains_only_our_own_refusal(index, monkeypatch, failure, shown):
    """The provider opens, and refuses only when it gets the text."""
    _publish_with_a_gap(index, monkeypatch, "zebra")

    def refuse(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(SemanticIndexer, "_embed_texts", refuse)
    result = index.manager.sync_repository_index(index.repo_id)
    assert result.semantic_incomplete["error"] == f"Semantic repair failed ({shown})"


def test_refused_key_names_the_setting_to_change(index, monkeypatch):
    advice = "Set OPENAI_API_KEY to a real key."

    def refuse(*_args, **_kwargs):
        raise ModelEndpointRefused(advice)

    _add(index, "zebra")
    monkeypatch.setattr("mcp_server.utils.semantic_indexer.create_embedding_provider", refuse)
    index.manager.dispatcher._semantic_registry.evict(index.repo_id)
    # First the update of a new commit, then a retry that finds only the gap.
    for action in ("incremental_update", "up_to_date"):
        result = index.manager.sync_repository_index(index.repo_id)
        assert result.action == action, result.error
        assert result.semantic_incomplete == {"stage": "embedding", "error": advice}
        assert _finds(index, "zebra")
        assert advice in _semantic(index).remediation


@pytest.mark.parametrize("fault", ["shutdown", "edit", "interrupt"])
def test_stopped_retry_keeps_the_published_index(index, monkeypatch, fault):
    before = _publish_with_a_gap(index, monkeypatch, "zebra")
    source = index.repo / "pad1.py"
    text = source.read_text()
    embed = SemanticIndexer._embed_texts

    def stop(self, *args, **kwargs):
        if fault == "shutdown":
            index.manager.request_shutdown()
        else:
            source.write_text(text + "# edited during the retry\n")
        return embed(self, *args, **kwargs)

    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if fault == "interrupt":
            patch.setattr(index.manager, "_copy_retained_vectors", interrupt)
            with pytest.raises(KeyboardInterrupt):
                index.manager.sync_repository_index(index.repo_id)
        else:
            patch.setattr(SemanticIndexer, "_embed_texts", stop)
            result = index.manager.sync_repository_index(index.repo_id)
            assert result.action == "failed"
            assert result.previous_generation_serving
            assert not result.failure_recorded
    source.write_text(text)
    index.manager._shutdown.clear()

    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason is None
    assert _state(index) == RepositoryReadinessState.READY
    assert _finds(index, "zebra")
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None
    assert _semantic(index).ready


def test_corrupt_retained_generation_does_not_matter(index, monkeypatch):
    retained = Path(index.registry.get(index.repo_id).index_path)
    _publish_with_a_gap(index, monkeypatch, "zebra")
    assert retained != Path(index.registry.get(index.repo_id).index_path)
    retained.write_bytes(b"not a database" * 512)

    head = _add(index, "okapi")
    result = index.manager.sync_repository_index(index.repo_id)

    assert result.action == "incremental_update", result.error
    assert index.registry.get(index.repo_id).last_indexed_commit == head
    assert _finds(index, "okapi")
    assert result.semantic_incomplete is None
    assert _semantic(index).ready


def test_retry_embeds_again_what_the_store_has_lost(index, monkeypatch, caplog):
    _publish_with_a_gap(index, monkeypatch, "zebra")
    with _published_indexer(index) as published:
        points, _ = published.qdrant.scroll(published.collection, limit=100)
        lost = next(
            point.id for point in points if (point.payload or {}).get("relative_path") == "pad3.py"
        )
        published.qdrant.delete(published.collection, [lost], wait=True)

    index.written.clear()
    repaired = index.manager.sync_repository_index(index.repo_id)

    assert repaired.semantic_incomplete is None, repaired.error
    assert "embedding all files again" in caplog.text
    assert {"pad3.py", "zebra.py"} <= set(index.written)
    assert _semantic(index).ready
    assert index.manager.sync_repository_index(index.repo_id).action == "up_to_date"


def _change_model(index, patch, *, served, **answer):
    """Use another embedding model: the profile names it, or only the server returns it."""
    with _published_indexer(index) as published:
        provider = published.embedding_client
    if not served:
        settings = settings_module.get_settings()
        profiles = json.loads(settings.semantic_profiles_json)
        profiles["fixture"]["model_name"] = "another-model"
        patch.setattr(settings, "semantic_profiles_json", json.dumps(profiles))
    patch.setattr(
        provider,
        "_factory",
        lambda texts, role: _openai_response(
            texts, role, **(answer or {"served_model": "another-model"})
        ),
    )


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("served", [False, True])
def test_changed_embedding_model_is_named(index, monkeypatch, served, retry):
    _publish_with_a_gap(index, monkeypatch, "zebra")
    if not retry:
        _add(index, "okapi")
    with monkeypatch.context() as patch:
        _change_model(index, patch, served=served)
        result = index.manager.sync_repository_index(index.repo_id)
        assert result.action == ("up_to_date" if retry else "incremental_update"), result.error
        problem = result.semantic_incomplete
        assert "model" in problem["error"]
        assert ("--force-full" in problem["error"]) == (not served)
        assert "RuntimeError" not in problem["error"]
        assert "another-model" not in problem["error"]
        assert not problem["error"].endswith("...")
        assert _finds(index, "zebra")
        if not served:
            # The advice works: the new model embeds everything again.
            rebuilt = index.manager.rebuild_repository_index(index.repo_id)
            assert rebuilt.semantic_incomplete is None, rebuilt.error
            assert _semantic(index).ready


@pytest.mark.parametrize(
    "answer",
    [
        {"served_model": "another-model"},
        {"served_model": "another-model", "dimension": 16},
        {"dimension": 16},
    ],
)
def test_answer_that_does_not_fit_is_explained_the_same_way_every_time(
    index, monkeypatch, caplog, answer
):
    """The server must be corrected first; no command can help before that."""
    _add(index, "zebra")
    sync, rebuild = index.manager.sync_repository_index, index.manager.rebuild_repository_index
    with monkeypatch.context() as patch:
        _change_model(index, patch, served=True, **answer)
        results = [run(index.repo_id) for run in (sync, sync, rebuild, sync)]
        actions = [result.action for result in results]
        assert actions == ["incremental_update", "up_to_date", "full_index", "up_to_date"]
        errors = [result.semantic_incomplete["error"] for result in results]
        assert errors == [EmbeddingServerMismatch.advice] * 4
        assert EmbeddingServerMismatch.advice in _semantic(index).remediation
        assert "another-model" not in caplog.text
        assert _finds(index, "zebra")
    # The advice works.
    repaired = sync(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert _semantic(index).ready


@pytest.mark.parametrize("retry", [False, True])
def test_missing_collection_is_named_and_embedded_again(index, monkeypatch, caplog, retry):
    _publish_with_a_gap(index, monkeypatch, "zebra")
    with _published_indexer(index) as published:
        published.qdrant.delete_collection(published.collection)
    index.written.clear()
    if not retry:
        _add(index, "okapi")
        result = index.manager.sync_repository_index(index.repo_id)
        assert result.action == "incremental_update", result.error
        assert "no longer has the collection" in result.semantic_incomplete["error"]
        assert "Error" not in result.semantic_incomplete["error"]
        assert _finds(index, "okapi")
    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert {"hello.py", "pad3.py", "zebra.py"} <= set(index.written)
    assert _semantic(index).ready
    if retry:
        assert "no longer has the collection" in caplog.text


def test_one_rejected_file_does_not_hold_up_the_others(index, monkeypatch):
    # The rejected file sorts first, so its batch is also the first one.
    _publish_with_a_gap(index, monkeypatch, "aardvark", "okapi", "zebra")
    embed = SemanticIndexer._embed_texts

    def reject(self, texts, *args, **kwargs):
        if any("aardvark" in text for text in texts):
            raise RuntimeError("stand-in provider rejects this input")
        return embed(self, texts, *args, **kwargs)

    index.written.clear()
    with monkeypatch.context() as patch:
        patch.setattr(SemanticIndexer, "_embed_texts", reject)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete
    assert index.written == ["okapi.py", "zebra.py"]

    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert index.written == ["okapi.py", "zebra.py", "aardvark.py"]


def _reject(patch, *names):
    embed = SemanticIndexer._embed_texts

    def reject(self, texts, *args, **kwargs):
        if any(name in text for text in texts for name in names):
            raise RuntimeError("stand-in provider rejects this input")
        return embed(self, texts, *args, **kwargs)

    patch.setattr(SemanticIndexer, "_embed_texts", reject)


REJECTED = ("aardvark", "abacus", "abalone")


def test_adjacent_rejected_files_do_not_hold_up_the_others(index, monkeypatch):
    _publish_with_a_gap(index, monkeypatch, *REJECTED, "okapi", "zebra")
    index.written.clear()
    with monkeypatch.context() as patch:
        _reject(patch, *REJECTED)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete
    assert sorted(index.written) == ["okapi.py", "zebra.py"]


def test_rejected_files_at_both_ends_do_not_hold_up_the_others(index, monkeypatch):
    rejected = (*REJECTED, "yak", "zebra")
    _publish_with_a_gap(index, monkeypatch, *rejected, "okapi")
    index.written.clear()
    with monkeypatch.context() as patch:
        _reject(patch, *rejected)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete
    assert index.written == ["okapi.py"]


@pytest.mark.parametrize("fault, expected", [("outage", 4 + 1), ("rejects_every_file", 4 * 4 + 3)])
def test_a_repair_that_gets_nowhere_makes_few_calls(index, monkeypatch, fault, expected):
    """Four failures end a repair; a provider that still answers gets three more rounds."""
    _publish_with_a_gap(index, monkeypatch, *(f"extra{number:02}" for number in range(30)))
    embed, calls = SemanticIndexer._embed_texts, []

    def refuse(self, texts, *args, **kwargs):
        calls.append(texts)
        if fault == "outage" or texts != ["probe"]:
            raise RuntimeError("stand-in provider refuses")
        return embed(self, texts, *args, **kwargs)

    monkeypatch.setattr(SemanticIndexer, "_embed_texts", refuse)
    result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "up_to_date", result.error
    assert result.semantic_incomplete
    assert len(calls) == expected


def test_rejected_files_do_not_hold_up_files_without_summaries(index, monkeypatch):
    _publish_with_a_gap(index, monkeypatch, *REJECTED)
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "summaries")
        index.manager.sync_repository_index(index.repo_id)
    index.written.clear()
    with monkeypatch.context() as patch:
        _reject(patch, *REJECTED)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete
    assert index.written == ["zebra.py"]


def test_files_stored_just_before_a_time_limit_are_kept(index, monkeypatch):
    _publish_with_a_gap(index, monkeypatch, "okapi", "zebra")
    store_batch = SemanticIndexer.index_files_batch

    def run_out_of_time(self, paths, *args, **kwargs):
        first = [path for path in paths if Path(path).name == "okapi.py"]
        if first:
            store_batch(self, first, *args, **kwargs)
        raise TimeoutError("stand-in deadline")

    index.written.clear()
    with monkeypatch.context() as patch:
        patch.setattr(SemanticIndexer, "index_files_batch", run_out_of_time)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert "timeout" in result.semantic_incomplete["stage"]
    assert index.written == ["okapi.py"]

    index.written.clear()
    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert index.written == ["zebra.py"]


def test_releasing_a_build_keeps_a_failure_someone_else_recorded(index):
    info = index.registry.get(index.repo_id)
    owner = {
        "expected_registration_id": info.registration_id,
        "expected_generation": info.index_generation,
    }
    index.registry.begin_generation_mutation(index.repo_id, **owner)
    index.registry.update_staleness_reason(index.repo_id, "partial_index_failure")
    assert not index.registry.release_generation_mutation(index.repo_id, error="stopped", **owner)
    assert index.registry.get(index.repo_id).staleness_reason == "partial_index_failure"

    index.registry.begin_generation_mutation(index.repo_id, **owner)
    assert index.registry.release_generation_mutation(index.repo_id, error="stopped", **owner)
    assert index.registry.get(index.repo_id).staleness_reason is None


@pytest.mark.parametrize("damage", ["corrupt", "locked"])
def test_unreadable_index_is_not_called_current(index, monkeypatch, tmp_path, damage):
    info = _publish_with_a_gap(index, monkeypatch, "zebra")
    copy = tmp_path / "copy.db"
    SQLiteStore.snapshot_database(Path(info.index_path), copy)
    store = SQLiteStore(str(copy), path_resolver=PathResolver(index.repo))
    writer = sqlite3.connect(copy, isolation_level=None)
    try:
        # Leaving WAL mode removes the side files and lets one writer block readers.
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        if damage == "locked":
            writer.execute("BEGIN EXCLUSIVE")
        else:
            writer.close()
            copy.write_bytes(b"not a database" * 512)
        readiness = ReadinessClassifier.classify_semantic_registered(info, store)
    finally:
        writer.close()
        store.close()

    assert not readiness.ready
    assert "could not be read" in readiness.remediation
    assert "is current" not in readiness.remediation
    assert "last_failure" not in (readiness.evidence or {})


def test_stale_index_is_not_called_current(index, monkeypatch):
    _publish_with_a_gap(index, monkeypatch, "zebra")
    _add(index, "okapi")
    assert _state(index) == RepositoryReadinessState.STALE_COMMIT
    info = index.registry.get(index.repo_id)
    readiness = ReadinessClassifier.classify_semantic_registered(
        info, index.manager.store_registry.get(index.repo_id)
    )
    assert "did not finish" in readiness.remediation
    assert "is current" not in readiness.remediation


def test_marker_stays_until_nothing_is_missing(index, monkeypatch):
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        index.manager.sync_repository_index(index.repo_id)
    _add(index, "okapi")
    with monkeypatch.context() as patch:
        # As after a failed read: this update does not know about the gap.
        patch.setattr(index.manager, "_published_semantic_incomplete", lambda _info: None)
        result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete["stage"] == "incomplete"

    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert _semantic(index).ready


def test_index_with_missing_vectors_cannot_be_uploaded(index, monkeypatch, tmp_path):
    settings = SimpleNamespace(semantic_search_enabled=True)
    monkeypatch.setattr("mcp_server.artifacts.artifact_upload.get_settings", lambda: settings)
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "embedding")
        index.manager.sync_repository_index(index.repo_id)
    info = index.registry.get(index.repo_id)
    archive = tmp_path / "archive.tar.gz"
    uploader = IndexArtifactUploader(repo="owner/repo")

    with pytest.raises(ValueError, match="Semantic search is not ready for this index"):
        uploader.compress_indexes(
            archive,
            repo_path=index.repo,
            index_location=info.index_location,
            index_path=info.index_path,
        )
    assert not archive.exists()

    # The complete text may still be shared, but without the partial vectors.
    settings.semantic_search_enabled = False
    index.manager.dispatcher._semantic_registry.evict(index.repo_id)
    uploader.compress_indexes(
        archive,
        repo_path=index.repo,
        index_location=info.index_location,
        index_path=info.index_path,
    )
    with tarfile.open(archive) as packed:
        assert packed.getnames() == ["current.db"]
        packed.extract("current.db", tmp_path, filter="data")
    with closing(sqlite3.connect(tmp_path / "current.db")) as exported:
        assert exported.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0] == 0
        assert exported.execute("SELECT 1 FROM files WHERE relative_path='zebra.py'").fetchone()

    # So a receiver with another embedding model is not turned away either.
    metadata = uploader.create_metadata(
        hashlib.sha256(archive.read_bytes()).hexdigest(),
        archive.stat().st_size,
        repo_id=index.repo_id,
        tracked_branch="main",
        commit=info.last_indexed_commit,
        index_location=info.index_location,
        index_path=info.index_path,
    )
    assert metadata["semantic_profile_hash"] == LEXICAL_ONLY_SEMANTIC_PROFILE_HASH
    assert not validate_required_metadata_fields(metadata)
    receiver = IndexArtifactDownloader(repo="owner/repo")
    monkeypatch.setattr(receiver, "_get_requested_semantic_profiles", lambda: {"other": "x"})
    monkeypatch.setattr(
        "mcp_server.artifacts.artifact_download.get_settings",
        lambda: SimpleNamespace(semantic_embedding_model="another-model"),
    )
    assert receiver.check_compatibility(metadata) == (True, [])


def test_scoped_mcp_reindex_says_only_semantic_work_failed(index, monkeypatch):
    target = index.repo / "hello.py"
    outcome = IndexResult(
        IndexResultStatus.INDEXED, target, None, None, semantic={"semantic_failed": 1}
    )
    monkeypatch.setattr(index.manager.dispatcher, "index_file", lambda *_a, **_k: outcome)
    resolver = RepoResolver(index.registry, index.manager.store_registry)
    resolver._index_manager = index.manager

    blocks = asyncio.run(
        handle_reindex(
            arguments={"path": str(target)},
            dispatcher=index.manager.dispatcher,
            repo_resolver=resolver,
        )
    )

    payload = json.loads(blocks[0].text)
    assert payload["error"] == "Reindex failed"
    assert "Only semantic work failed" in payload["details"]
    assert payload["mutation_performed"] is False
    schema = next(tool.output_schema for tool in _build_tool_list() if tool.name == "reindex")
    jsonschema.validate(payload, schema)


def _refused_http_reindex(index, monkeypatch, path):
    resolver = RepoResolver(index.registry, index.manager.store_registry)
    resolver._index_manager = index.manager
    monkeypatch.setattr(gateway, "dispatcher", index.manager.dispatcher)
    monkeypatch.setattr(gateway, "repo_resolver", resolver)
    monkeypatch.setattr(gateway, "git_index_manager", index.manager)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda _request: resolver.resolve(index.repo))
    request = SimpleNamespace(headers={}, query_params={"repository": index.repo_id})
    with pytest.raises(gateway.HTTPException) as error:
        asyncio.run(gateway.reindex(request, path=path, current_user=None))
    return error.value


@pytest.mark.parametrize("text_failed", [False, True])
def test_scoped_http_reindex_says_only_semantic_work_failed(index, monkeypatch, text_failed):
    target = index.repo / "hello.py"
    semantic = {"semantic_failed": 1, "semantic_error": "provider body: def hello()"}
    outcome = IndexResult(
        IndexResultStatus.ERROR if text_failed else IndexResultStatus.INDEXED,
        target,
        None,
        None,
        semantic=None if text_failed else semantic,
    )
    monkeypatch.setattr(index.manager.dispatcher, "index_file", lambda *_a, **_k: outcome)
    before = index.registry.get(index.repo_id).index_generation

    error = _refused_http_reindex(index, monkeypatch, "hello.py")

    assert index.registry.get(index.repo_id).index_generation == before
    if text_failed:
        assert (error.status_code, error.detail) == (500, "Reindexing failed")
        return
    assert error.status_code == 409
    detail = error.detail
    assert detail["code"] == "reindex_failed"
    assert "Only semantic work failed" in detail["message"]
    # Nothing else to advise: the text is current, and a whole reindex would drop the vectors.
    assert detail["message"].endswith("Fix the cause and retry.")
    assert detail["semantic"] == {"stage": "failed", "error": "Semantic work did not complete"}
    assert detail["mutation_performed"] is False
    assert "provider body" not in json.dumps(detail)


@pytest.mark.parametrize("path", ["hello.py", "."])
def test_scoped_http_reindex_survives_a_vector_store_outage(index, monkeypatch, path):
    """An index without vectors used to go out of service, as if its text had failed."""
    monkeypatch.setattr("mcp_server.utils.semantic_indexer.QdrantClient", _stand_in_down)
    index.manager.dispatcher._semantic_registry.evict(index.repo_id)
    _add(index, "zebra")
    published = index.manager.sync_repository_index(index.repo_id)
    assert published.semantic_incomplete["stage"] == "vector_store", published.error
    before = index.registry.get(index.repo_id).index_generation

    error = _refused_http_reindex(index, monkeypatch, path)

    assert error.status_code == 409, error.detail
    assert error.detail["semantic"]["stage"] == "vector_store"
    assert "stand-in" not in json.dumps(error.detail)
    info = index.registry.get(index.repo_id)
    assert (info.index_generation, info.staleness_reason) == (before, None)
    assert _state(index) == RepositoryReadinessState.READY
    assert _finds(index, "zebra")


def _reindex_tool(index, path):
    resolver = RepoResolver(index.registry, index.manager.store_registry)
    resolver._index_manager = index.manager
    blocks = asyncio.run(
        handle_reindex(
            arguments={"path": str(path)},
            dispatcher=index.manager.dispatcher,
            repo_resolver=resolver,
        )
    )
    payload = json.loads(blocks[0].text)
    schema = next(tool.output_schema for tool in _build_tool_list() if tool.name == "reindex")
    jsonschema.validate(payload, schema)
    return payload


@pytest.mark.parametrize("path", ["hello.py", "."])
def test_scoped_mcp_reindex_survives_a_vector_store_outage(index, monkeypatch, path):
    before = index.registry.get(index.repo_id).index_generation
    with monkeypatch.context() as patch:
        patch.setattr("mcp_server.utils.semantic_indexer.QdrantClient", _stand_in_down)
        index.manager.dispatcher._semantic_registry.evict(index.repo_id)
        payload = _reindex_tool(index, index.repo / path)

    assert payload["error"] == "Reindex failed", payload
    assert "The vector store could not be used" in payload["details"]
    assert "stand-in" not in json.dumps(payload)
    assert payload["mutation_performed"] is False
    info = index.registry.get(index.repo_id)
    assert (info.index_generation, info.staleness_reason) == (before, None)
    assert _state(index) == RepositoryReadinessState.READY
    assert _finds(index, "hello", query="hello")
    # The stored vectors were kept, so nothing is left to repair.
    assert _semantic(index).ready


def test_missing_vector_store_key_is_explained_everywhere(index, monkeypatch):
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:9")
    for name in ("QDRANT_API_KEY", "QDRANT_REQUIRE_API_KEY", "QDRANT_USE_SERVER"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(QdrantAuthConfigError) as error:
        resolve_qdrant_server_api_key()
    reason = str(error.value)
    assert "QDRANT_REQUIRE_API_KEY=false" in reason
    index.manager.dispatcher._semantic_registry.evict(index.repo_id)
    _add(index, "zebra")

    # First the update of a new commit, then a retry that finds only the gap.
    for action in ("incremental_update", "up_to_date"):
        result = index.manager.sync_repository_index(index.repo_id)
        assert result.action == action, result.error
        assert result.semantic_incomplete == {"stage": "vector_store", "error": reason}
        assert _finds(index, "zebra")
    refused = _refused_http_reindex(index, monkeypatch, "hello.py")
    assert refused.status_code == 409
    assert refused.detail["semantic"]["error"] == reason
    assert reason in _reindex_tool(index, index.repo / "hello.py")["details"]


PEM_BEGIN, PEM_END = (f"-----{edge} PRIVATE KEY-----" for edge in ("BEGIN", "END"))


@pytest.mark.parametrize(
    "text, shown",
    [
        ("Set QDRANT_REQUIRE_API_KEY=false only for tests", None),
        ("QDRANT_REQUIRE_API_KEY=true.", None),
        ("QDRANT_API_KEY=false-but-secret", "[REDACTED]"),
        ("QDRANT_API_KEY=true.secret", "[REDACTED]"),
        ("QDRANT_API_KEY=falsehood", "[REDACTED]"),
        ("QDRANT_API_KEY = private-value", "[REDACTED]"),
        ("password: private-value; next", "[REDACTED]; next"),
        ("x.my-api_key.name\t=\tprivate-value, next", "[REDACTED], next"),
        ("sk-abcdef.token=private-value", "[REDACTED]"),
        ("Authorization: Bearer private-value", "[REDACTED]"),
        ("Authorization: Basic cHJpdmF0ZQ== next", "[REDACTED] next"),
        ("Authorization: Token private-value next", "[REDACTED] [REDACTED] next"),
        ("authorization=ApiKey private/value+== next", "[REDACTED] [REDACTED] next"),
        ("Proxy-Authorization: Negotiate cHJpdmF0ZQ==, x", "[REDACTED] [REDACTED], x"),
        ("{'Authorization': Token private}", "{'Authorization': Token [REDACTED]}"),
        (
            'Authorization: Digest username="private", uri="/a", response=private\nnext',
            "[REDACTED] [REDACTED]\nnext",
        ),
        (
            "Authorization: AWS4-HMAC-SHA256 Credential=private/s3, Signature=private\nnext",
            "[REDACTED] [REDACTED]\nnext",
        ),
        ("authorization: missing header", "[REDACTED] header"),
        ("Authorization is required, token first", None),
        ("token: bearer password = private-value", "[REDACTED] [REDACTED]"),
        (f"{PEM_BEGIN}\nprivate\n{PEM_END}token=private", "[REDACTED][REDACTED]"),
        (f"key {PEM_BEGIN}\nprivate", "key [REDACTED]"),
        (f"secret: {PEM_BEGIN}\nprivate\n{PEM_END} next", "[REDACTED] next"),
        ("https://user:private@host/path", "https://[REDACTED]host/path"),
        ("redis://:private@host:6379/0", "redis://[REDACTED]host:6379/0"),
        ("https://private@host and ssh://git@host", "https://[REDACTED]host and ssh://git@host"),
        ("https://host/docs?mail=a@host&monkey=1", None),
        ("GET /v1?key=private&alt=json", "GET /v1?key=[REDACTED]&alt=json"),
        ("key AIzaSyPrivate0123456789private01234567, next", "key [REDACTED], next"),
        ('password = """private\nprivate""" next', 'password = """[REDACTED]""" next'),
        ("'token': '''private\nprivate", "'token': '''[REDACTED]"),
        (
            '{"password": 12345, "total_tokens": 512}',
            '{"password": [REDACTED], "total_tokens": 512}',
        ),
        ("no token here, only words: see docs", None),
        (
            '{"api_key": "a b, c", "max_tokens": 512}',
            '{"api_key": "[REDACTED]", "max_tokens": 512}',
        ),
        ("{'x-token' : 'private', 'n': 'kept'}", "{'x-token' : '[REDACTED]', 'n': 'kept'}"),
        ('password="private value" next', 'password="[REDACTED]" next'),
        ("password = 'it\\'s private' next", "password = '[REDACTED]' next"),
        (r"password='\'private' next", "password='[REDACTED]' next"),
        (r'"secret": "private\\", "n": "kept"', '"secret": "[REDACTED]", "n": "kept"'),
        ("{b'api-key': b'private'}", "{b'api-key': b'[REDACTED]'}"),
        ('"Authorization": "Basic cHJp dmF0ZQ=="', '"Authorization": "[REDACTED]"'),
        ("Authorization: Bearer my-secret-abc123 x", "[REDACTED] [REDACTED] x"),
        ("authorization=Basic my/token+abc== x", "[REDACTED] [REDACTED] x"),
        ('"token": "private, cut', '"token": "[REDACTED]'),
        ("token: 'private, cut\nnext line", "token: '[REDACTED]\nnext line"),
        ('"QDRANT_REQUIRE_API_KEY": "false"', None),
        ("api_key_env = 'OPENAI_API_KEY'", None),
        ("password='' and token=\"\"", None),
        ('{"detail": "Missing token:", "code": "a"}', None),
        ('{"detail": "Missing token:"}', None),
        ("Unexpected token: '}' at line 3", None),
        ('{"error": "invalid_api_key", "param": "token"}', None),
        ("The \"password\" field is required, not 'token'", None),
        ('client.login(token("name"), password)', None),
    ],
)
def test_redaction_keeps_switches_but_no_values(text, shown):
    assert redact_secrets(text) == (shown or text)


@pytest.mark.parametrize(
    "text, shown",
    [
        ("Authorization: SSWS private private", "[REDACTED]"),
        ("authorization=My-Scheme id=private;sig=private\nnext", "[REDACTED]\nnext"),
        ('Authorization: Own user="private one", sig="private" x', "[REDACTED]"),
        ("Authorization: Own 'private one' it's", "[REDACTED]"),
        ('Authorization: Own {"user":"private"}\nnext', "[REDACTED]\nnext"),
        ("curl -H 'Authorization: SSWS private' host", "curl -H '[REDACTED]' host"),
        ('{"d": "Authorization: SSWS private", "n": 1}', '{"d": "[REDACTED]", "n": 1}'),
        (r'"{\"d\": \"Authorization: SSWS private\"}"', r'"{\"d\": \"[REDACTED]\"}"'),
        ('{"Authorization": "SSWS private", "n": 1}', '{"Authorization": "[REDACTED]", "n": 1}'),
        ("Authorization: custom private1", "[REDACTED]"),
        ("Authorization:\r\n SSWS\r\n\tprivate\r\nHost: h", "[REDACTED]\nHost: h"),
        ('Authorization: Digest a="private",\r\n b="private"\nnext', "[REDACTED] [REDACTED]\nnext"),
        ("Authorization: Own a=private,\n b=private\n Host: h", "[REDACTED]\n Host: h"),
        ("('Authorization', 'SSWS private')", "('Authorization', '[REDACTED]')"),
        ("[(b'authorization', b'private1'), 1]", "[(b'authorization', b'[REDACTED]'), 1]"),
        (
            '[["Proxy-Authorization", "Own private"], 1]',
            '[["Proxy-Authorization", "[REDACTED]"], 1]',
        ),
        (r'"[\"Authorization\", \"Own private\"]"', r'"[\"Authorization\", \"[REDACTED]\"]"'),
        ("Authorization: a/b private, x (private)", "[REDACTED]"),
        ("Authorization: id=private sig=private", "[REDACTED]"),
        (r'{"d": "Authorization: \"Own private\", x"}', r'{"d": "[REDACTED]"[REDACTED]\", x"}'),
        (
            '{"Authorization": "Own private=", "n": 403}',
            '{"Authorization": "[REDACTED]", "n": 403}',
        ),
        ("curl -H 'Authorization: Own private==' host -d x", "curl -H '[REDACTED]' host -d x"),
        ('"Authorization: Own a=\\"private\\", b=private=", 1', '"[REDACTED]", 1'),
        # Ordinary text.
        ('{"authorization": {"type": "object"}, "n": 1}', None),
        ("password='' and authorization='' next 1", None),
        ("authorization failed: not permitted", None),
        ("Authorization failed: Not permitted for user 12", None),
        ("authorization: missing header, see the guide.", "[REDACTED] header, see the guide."),
        ('{"d": "authorization: missing header", "n": 1}', '{"d": "[REDACTED] header", "n": 1}'),
        ("Missing authorization:\nPlease log in", "Missing [REDACTED] log in"),
        ("authorization=false (default)", None),
        ("missing one of ['authorization', 'x-api-key']", None),
        ("check('authorization', 'must not be empty')", None),
    ],
)
def test_redaction_of_header_lines(text, shown):
    assert redact_secrets(text) == (shown or text)


@pytest.mark.parametrize(
    "unit",
    [
        "authorization:",
        "authorization:x ",
        "authorization: a b",
        "authorization:x\n ",
        'authorization:x a="',
        "authorization:x \\",
        "'authorization','",
        "'authorization','x \\",
        " a",
        " A",
        "\n a",
        "\n a:",
        '="',
        "\\'",
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_redaction_time_for_long_header_lines(unit, strict):
    """The cost follows the length of the text, up to 400,000 characters."""

    def cost(size):
        text, best = ("authorization: X y" + unit * size)[:size], float("inf")
        for _ in range(3):
            start = time.process_time()
            redact_secrets(text, strict=strict)
            best = min(best, time.process_time() - start)
        return best

    assert cost(400_000) < 24 * cost(50_000)


@pytest.mark.parametrize(
    "value", ["private", 'pri"v\\ate', "it's, \\\\ private\n", "\\", '"a" "b"']
)
@pytest.mark.parametrize("levels", [1, 2, 3])
def test_redaction_of_json_inside_json(value, levels):
    def nest(secret):
        text = json.dumps({"a": "kept", "api_key": secret, "b": "kept too"})
        for _ in range(levels - 1):
            text = json.dumps({"body": text, "c": "kept as well"})
        return text

    # The value "\\" is longer than one character once it is written as JSON.
    assert redact_secrets(nest(value)) == nest("[REDACTED]")


@pytest.mark.parametrize(
    "unit",
    [
        "token",
        "a",
        "token ",
        "token:basic ",
        "authorization:token ",
        "authorization:digest ",
        "bearer ",
        " ",
        "://a:",
        PEM_BEGIN,
        PEM_END,
        "KEY-----",
        "token='",
        "token='''",
        "://a",
        "?key=",
        "AIza",
        'token:"x"',
        '"token" : \\"',
        "token:'\\",
        "\\",
        "'",
    ],
)
@pytest.mark.parametrize("strict", [False, True])
def test_redaction_time_grows_with_the_text_only(unit, strict):
    """The cost follows the length of the text."""

    def cost(count):
        text, best = "token" + unit * count, float("inf")
        for _ in range(3):
            runs, start = 0, time.process_time()
            while (spent := time.process_time() - start) < 0.005:
                redact_secrets(text, strict=strict)
                runs += 1
            best = min(best, spent / runs)
        return best

    assert cost(400) < 24 * cost(50)


@pytest.mark.parametrize("text_failed", [False, True])
def test_scoped_update_keeps_the_previous_index_and_records_a_text_failure(index, text_failed):
    before = index.registry.get(index.repo_id)
    resolver = RepoResolver(index.registry, index.manager.store_registry)
    resolver._index_manager = index.manager
    ctx = resolver.resolve_ready(index.repo)
    outcome = IndexResult(
        IndexResultStatus.ERROR if text_failed else IndexResultStatus.INDEXED,
        index.repo / "hello.py",
        None,
        None,
        semantic=None if text_failed else {"semantic_failed": 1, "semantic_stage": "failed"},
    )
    expected = RepositoryMutationNeedsRebuild if text_failed else RepositoryMutationOwnerChanged
    with pytest.raises(expected) as failure:
        run_repository_mutation(resolver, ctx, lambda _stage: outcome)
    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason == ("partial_index_failure" if text_failed else None)
    assert failure.value.sync.previous_generation_serving
    assert "stays in service" in str(failure.value) or not text_failed
    assert _state(index) == RepositoryReadinessState.READY
    assert _semantic(index).ready


def _die_during_build(index, monkeypatch, *, semantic, indexed=False):
    """Leave the fence and owner record of a build whose process was killed.

    It built the ``indexed`` commit again, or one that was rewritten since.
    """
    info = index.registry.get(index.repo_id)
    commit = info.last_indexed_commit if indexed else "f" * 40
    owner_records.record_rebuild_owner(
        index.repo,
        registration_id=info.registration_id,
        published_generation=info.index_generation,
        target_commit=commit,
        semantic_commit=commit if semantic else None,
        index_file=(
            owner_records.index_identity(info.index_path, info.index_generation)
            if semantic
            else None
        ),
    )
    index.registry.begin_generation_mutation(
        index.repo_id,
        expected_registration_id=info.registration_id,
        expected_generation=info.index_generation,
    )
    monkeypatch.setattr(owner_records, "_pid_alive", lambda _pid: False)


def test_hard_exit_during_semantic_work_resumes_with_text_first(index, monkeypatch):
    _die_during_build(index, monkeypatch, semantic=True)
    assert _state(index) == RepositoryReadinessState.READY
    assert _finds(index, "pad1", query="pad1")

    _add(index, "zebra")
    index.written.clear()
    result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete["stage"] == "interrupted"
    assert index.written == []
    assert _finds(index, "zebra")

    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert {"pad1.py", "zebra.py"} <= set(index.written)
    assert _semantic(index).ready
    assert index.manager.sync_repository_index(index.repo_id).action == "up_to_date"


@pytest.mark.parametrize("request_by", ["poller", "sync", "sync --all", "reindex"])
def test_forced_build_after_a_hard_exit_runs_semantics_only_for_an_operator(
    index, monkeypatch, request_by
):
    automatic = request_by == "poller"
    _die_during_build(index, monkeypatch, semantic=True, indexed=True)
    _add(index, "zebra")
    _git(index.repo, "commit", "--amend", "-m", "rewritten")
    index.written.clear()

    if automatic:  # What the ref poller asks for after a force-push.
        result = index.manager.enqueue_full_rescan(index.repo_id, require_auto_sync=True)
    elif request_by == "sync --all":
        result = index.manager.sync_all_repositories(force_full=True)[index.repo_id]
    elif request_by == "reindex":  # The MCP tool and POST /reindex.
        result = index.manager.rebuild_repository_index(index.repo_id)
    else:
        result = index.manager.sync_repository_index(index.repo_id, force_full=True)

    assert result.action == "full_index", result.error
    assert _finds(index, "zebra")
    if automatic:
        assert result.semantic_incomplete["stage"] == "interrupted"
        assert index.written == []
    else:
        assert result.semantic_incomplete is None
        assert "zebra.py" in index.written


@pytest.mark.parametrize("end", ["fails", "is stopped"])
def test_warning_outlives_a_text_first_build_that_does_not_publish(index, monkeypatch, end):
    """Otherwise the next automatic build repeats the work that ended a process."""
    _die_during_build(index, monkeypatch, semantic=True, indexed=True)
    _add(index, "zebra")
    _git(index.repo, "commit", "--amend", "-m", "rewritten")
    index.written.clear()

    def stop(stage):
        if stage == "before_replacement":
            if end == "fails":
                raise ValueError("synthetic parser fault")
            raise RebuildShutdownRequested("synthetic shutdown")

    for _start in range(2):
        with monkeypatch.context() as patch:
            patch.setattr(index.manager, "_rebuild_checkpoint", stop)
            failed = index.manager.enqueue_full_rescan(index.repo_id, require_auto_sync=True)
        assert failed.action == "failed" and failed.previous_generation_serving
        assert index.registry.get(index.repo_id).staleness_reason == (
            "partial_index_failure" if end == "fails" else None
        )
    result = index.manager.enqueue_full_rescan(index.repo_id, require_auto_sync=True)
    assert result.action == "full_index", result.error
    assert result.semantic_incomplete["stage"] == "interrupted"
    assert index.written == []
    assert _finds(index, "zebra")

    # Publishing settled it, and an operator still gets everything.
    assert not (index.repo / ".mcp-index" / "rebuild-owner.json").exists()
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None
    assert "zebra.py" in index.written


def test_first_build_that_semantic_work_ended_publishes_text_next(index, monkeypatch):
    index.manager.store_registry.close(index.repo_id)
    index.registry.unregister_repository(index.repo_id)
    index.repo_id = index.registry.register_repository(str(index.repo))
    _die_while_embedding(index)
    assert index.registry.get(index.repo_id).last_indexed_commit is None

    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "full_index", result.error
    assert result.semantic_incomplete["stage"] == "interrupted"
    assert index.written == []
    assert _finds(index, "pad1", query="pad1")
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None
    assert _semantic(index).ready


@pytest.mark.parametrize("budget", ["1", "0"])
def test_a_spent_summary_budget_is_not_retried_automatically(index, monkeypatch, budget):
    """The budget is a chosen limit; missing summaries for another reason are a fault."""
    monkeypatch.setenv("SEMANTIC_SUMMARY_PASS_BUDGET", budget)
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        _break_semantics(patch, "summaries")
        result = index.manager.sync_repository_index(index.repo_id, force_full=True)
    assert result.action == "full_index", result.error
    assert result.semantic_incomplete["stage"].startswith("blocked_")
    spent = budget == "1"
    assert ("SEMANTIC_SUMMARY_PASS_BUDGET" in result.semantic_incomplete["error"]) is spent
    wanted = index.manager.semantic_retry_wanted(index.registry.get(index.repo_id))
    assert wanted is not spent
    # An operator's sync continues either way.
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None


def test_unusable_settings_do_not_hide_that_semantic_work_ended_a_process(
    index, monkeypatch, tmp_path
):
    _die_during_build(index, monkeypatch, semantic=True, indexed=True)
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        named = _unusable_settings(patch, "json", tmp_path)
        result = index.manager.enqueue_full_rescan(index.repo_id, require_auto_sync=True)
    assert result.action == "full_index", result.error
    assert named in result.semantic_incomplete["error"]
    assert _finds(index, "zebra")

    # Repairing the settings does not make the dangerous work safe to retry unasked.
    index.written.clear()
    assert not index.manager.semantic_retry_wanted(index.registry.get(index.repo_id))
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None
    assert "zebra.py" in index.written


@pytest.mark.parametrize("after_semantic_kill", [False, True])
def test_killed_restore_passes_on_the_warning_of_a_killed_build(
    index, monkeypatch, after_semantic_kill
):
    monkeypatch.setattr(owner_records, "_pid_alive", lambda _pid: False)
    if after_semantic_kill:
        _die_during_build(index, monkeypatch, semantic=True)

    class Killed(BaseException):
        """Stands in for SIGKILL: neither the fence nor the record is cleaned up."""

    def die(_stage):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr("mcp_server.storage.git_index_manager.clear_rebuild_owner", lambda *_: None)
        with pytest.raises(Killed):
            index.manager._rebuild_repository_index_locked(
                index.repo_id, stage_operation=die, replace_derived=True
            )
    assert _state(index) == RepositoryReadinessState.READY

    _add(index, "zebra")
    index.written.clear()
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    if after_semantic_kill:
        assert result.semantic_incomplete["stage"] == "interrupted"
        assert index.written == []
    else:
        assert result.semantic_incomplete is None
        assert index.written == ["zebra.py"]


def _die(*_args, **_kwargs):
    os._exit(41)


def _in_another_process(index, work):
    """Run ``work`` as a server of its own would; return how that process ended."""
    # The child must open its own handles, not share the parent's.
    index.manager.dispatcher._semantic_registry.evict(index.repo_id)
    index.manager.store_registry.close(index.repo_id)
    pid = os.fork()
    if pid == 0:
        try:
            work()
            os._exit(0)
        finally:
            os._exit(42)
    # A child that hangs is ended, so this test cannot block the run.
    deadline = time.monotonic() + 120
    ended, status = os.waitpid(pid, os.WNOHANG)
    while not ended and time.monotonic() < deadline:
        time.sleep(0.05)
        ended, status = os.waitpid(pid, os.WNOHANG)
    if not ended:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        pytest.fail("The child process did not end in 120 seconds")
    return os.waitstatus_to_exitcode(status)


def _die_while_embedding(index, **sync):
    """Sync in a process of its own that ends in its first embedding call."""

    def work():
        SemanticIndexer._embed_texts = _die
        index.manager.sync_repository_index(index.repo_id, **sync)

    assert _in_another_process(index, work) == 41


def _kill_in_the_text_phase(index, **sync):
    """The same, but killed before any semantic work begins."""

    def kill(*_args, **_kwargs):
        os.kill(os.getpid(), signal.SIGKILL)

    def work():
        SQLiteStore.store_file = index.manager._incremental_index_update = kill
        index.manager.sync_repository_index(index.repo_id, **sync)

    assert _in_another_process(index, work) == -signal.SIGKILL


def test_process_killed_while_embedding_leaves_text_usable(index):
    before = index.registry.get(index.repo_id)
    _add(index, "zebra")
    _die_while_embedding(index)

    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason == "index_publication_pending"
    assert _state(index) == RepositoryReadinessState.STALE_COMMIT

    first = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert first.action == "incremental_update", first.error
    assert first.semantic_incomplete["stage"] == "interrupted"
    assert index.written == []
    assert _finds(index, "zebra")

    repaired = index.manager.sync_repository_index(index.repo_id)
    assert repaired.semantic_incomplete is None, repaired.error
    assert _semantic(index).ready


@pytest.mark.parametrize("after_semantic_kill", [False, True])
def test_killed_text_only_build_leaves_the_index_usable(index, monkeypatch, after_semantic_kill):
    """Its published index used to need a full rebuild, with the dangerous semantic work."""
    if after_semantic_kill:
        _die_during_build(index, monkeypatch, semantic=True)
    else:
        monkeypatch.setattr(index.manager.dispatcher, "_semantic_enabled", False)
        monkeypatch.setattr(owner_records, "_pid_alive", lambda _pid: False)
    before = index.registry.get(index.repo_id)
    _add(index, "zebra")

    class Killed(BaseException):
        """Stands in for SIGKILL: neither the fence nor the record is cleaned up."""

    def die(stage):
        if stage == "before_replacement":
            raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(index.manager, "_rebuild_checkpoint", die)
        patch.setattr("mcp_server.storage.git_index_manager.clear_rebuild_owner", lambda *_: None)
        with pytest.raises(Killed):
            index.manager.sync_repository_index(index.repo_id)

    info = index.registry.get(index.repo_id)
    assert info.index_generation == before.index_generation
    assert info.staleness_reason == "index_publication_pending"
    assert _state(index) == RepositoryReadinessState.STALE_COMMIT
    index.written.clear()
    result = index.manager.sync_repository_index(index.repo_id)
    assert result.action == "incremental_update", result.error
    assert _finds(index, "zebra")
    assert index.written == []
    if after_semantic_kill:
        assert result.semantic_incomplete["stage"] == "interrupted"


def test_hard_exit_of_any_other_build_still_requires_a_rebuild(index, monkeypatch):
    _die_during_build(index, monkeypatch, semantic=False)
    assert _state(index) == RepositoryReadinessState.MISSING_PROVENANCE


@pytest.mark.parametrize("killed", [_kill_in_the_text_phase, _die_while_embedding])
@pytest.mark.parametrize("build", ["forced", "repair of a gap"])
def test_killed_build_of_the_indexed_commit_costs_the_next_one_nothing(
    index, monkeypatch, killed, build
):
    if build == "forced":
        expected = ["zebra.py"]
        killed(index, force_full=True)
    else:
        expected = ["gap.py", "zebra.py"]
        _publish_with_a_gap(index, monkeypatch, "gap")
        killed(index)
    index.written.clear()
    same = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert same.action == "up_to_date" and index.written == []

    _add(index, "zebra")
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete is None
    assert sorted(index.written) == expected
    assert _semantic(index).ready


def test_next_commit_is_text_first_once_it_ended_a_process_too(index):
    _die_while_embedding(index, force_full=True)
    _add(index, "zebra")
    _die_while_embedding(index, require_auto_sync=True)
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete["stage"] == "interrupted"
    assert index.written == []
    assert _finds(index, "zebra")


@pytest.mark.parametrize("phase", ["text", "copying vectors", "checking vectors"])
def test_only_semantic_work_makes_a_killed_build_text_first(index, phase):
    _add(index, "zebra")
    if phase == "text":
        _kill_in_the_text_phase(index, require_auto_sync=True)
    else:
        step = (
            "_copy_retained_vectors" if phase == "copying vectors" else "_finalize_staged_vectors"
        )

        def work():
            setattr(index.manager, step, _die)
            index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)

        assert _in_another_process(index, work) == 41
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    assert _finds(index, "zebra")
    if phase == "text":
        assert result.semantic_incomplete is None
        assert index.written == ["zebra.py"]
    else:
        assert result.semantic_incomplete["stage"] == "interrupted"
        assert index.written == []


@pytest.mark.parametrize("update", [None, "scoped", "scoped, semantic search off"])
def test_scoped_update_keeps_the_warning_for_the_next_server(index, monkeypatch, update):
    """Publishing removes the build record, so the published gap has to carry it."""
    _publish_with_a_gap(index, monkeypatch, "gap")

    def server_start():
        SemanticIndexer._embed_texts = _die
        now = [1000.0]
        ref_poller.time = SimpleNamespace(monotonic=lambda: now[0])
        resolver = SimpleNamespace(classify=lambda _path: None)
        poller = ref_poller.RefPoller(index.registry, index.manager, None, resolver)
        index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
        for _poll in range(3):
            poller._poll_one(index.registry.get(index.repo_id))
            now[0] += 300

    assert _in_another_process(index, server_start) == 41
    assert _in_another_process(index, server_start) == 0
    if update:  # What `history ingest` does.
        with monkeypatch.context() as patch:
            if "off" in update:
                patch.setattr(index.manager.dispatcher, "_semantic_enabled", False)
            resolver = RepoResolver(index.registry, index.manager.store_registry)
            resolver._index_manager = index.manager
            ctx = resolver.resolve_ready(index.repo)
            resolver.mutate(ctx, lambda _stage: {"stored": 1}, writes_vectors=False)
        assert not (index.repo / ".mcp-index" / "rebuild-owner.json").exists()
    assert _in_another_process(index, server_start) == 0

    if update and "off" in update:
        return  # The vectors then no longer match a profile, whatever happened before.
    # The next commit still repairs only what is missing.
    index.written.clear()
    _add(index, "zebra")
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.semantic_incomplete is None, result.error
    assert sorted(index.written) == ["gap.py", "zebra.py"]


def test_vector_store_outage_does_not_hide_that_semantic_work_ended_a_process(index, monkeypatch):
    _die_while_embedding(index, force_full=True)
    _add(index, "zebra")
    with monkeypatch.context() as patch:
        patch.setattr(index.manager, "_copy_retained_vectors", _stand_in_down)
        result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete["stage"] == "interrupted"
    assert not index.manager.semantic_retry_wanted(index.registry.get(index.repo_id))


def test_a_build_with_a_failed_file_starts_no_semantic_work(index, monkeypatch):
    """Such a stage is never published, and each automatic try would pay for it again."""
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "BOOM" in content:
            raise RuntimeError("synthetic parser fault")
        return parse(self, path, content)

    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    monkeypatch.setattr(PythonPlugin, "indexFile", raising)
    (index.repo / "bad.py").write_text("BOOM = 1\n")
    _add(index, "zebra")  # Indexed after the failed file.
    actions = []
    for _try in range(3):
        result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
        actions.append((result.action, "synthetic parser fault" in str(result.error)))
    assert actions == [("failed", True)] * 3
    assert index.written == []

    (index.repo / "bad.py").write_text("def repaired_marker():\n    return 1\n")
    _commit_all(index.repo, "repair")
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "full_index", result.error
    assert result.semantic_incomplete is None
    assert {"bad.py", "zebra.py", "pad1.py"} <= set(index.written)
    assert len(index.written) == len(set(index.written))
    assert _semantic(index).ready
    assert _finds(index, "bad", query="repaired_marker")


def test_a_failed_rename_keeps_the_other_renamed_files_from_being_embedded(index, monkeypatch):
    for name in ("old_a", "old_b", "old_c"):
        _add(index, name)
    assert index.manager.sync_repository_index(index.repo_id).semantic_incomplete is None
    index.written.clear()
    parse = PythonPlugin.indexFile

    def raising(self, path, content):
        if "BOOM" in content:
            raise RuntimeError("synthetic parser fault")
        return parse(self, path, content)

    monkeypatch.setenv("MCP_PLUGIN_SANDBOX_DISABLE", "1")
    monkeypatch.setattr(PythonPlugin, "indexFile", raising)
    for name in ("a", "b", "c"):
        (index.repo / f"old_{name}.py").rename(index.repo / f"new_{name}.py")
    with (index.repo / "new_a.py").open("a") as stream:
        stream.write("# BOOM\n")
    _commit_all(index.repo, "rename")

    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)

    assert (result.action, "Failed to move old_a.py" in str(result.error)) == ("failed", True)
    assert index.written == []


def test_an_interrupted_build_vouches_for_no_index_the_registry_will_not_release(
    index, monkeypatch
):
    def stop(stage):
        if stage == "before_replacement":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(index.manager, "_rebuild_checkpoint", stop)
        patch.setattr(index.registry, "release_generation_mutation", lambda *a, **k: False)
        with pytest.raises(KeyboardInterrupt):
            index.manager.sync_repository_index(index.repo_id, force_full=True)

    assert _state(index) == RepositoryReadinessState.MISSING_PROVENANCE


@pytest.mark.parametrize("killed", [False, True])
@pytest.mark.parametrize("end", ["stopped", "interrupted", "semantic work failed"])
def test_index_stays_in_service_while_a_stopped_build_ends(index, monkeypatch, end, killed):
    """The build record vouches for the index until the registry does."""
    if end == "semantic work failed":
        _publish_with_a_gap(index, monkeypatch, "gap")
    index.written.clear()
    release = index.registry.release_generation_mutation
    seen = []

    def look(*args, **kwargs):
        if killed:
            _die()
        seen.append((_state(index), _finds(index, "pad1", query="pad1")))
        released = release(*args, **kwargs)
        seen.append((_state(index), released))
        return released

    def stop(stage):
        if stage == "before_replacement" and end != "semantic work failed":
            raise (
                KeyboardInterrupt if end == "interrupted" else RebuildShutdownRequested("synthetic")
            )

    def build():
        with monkeypatch.context() as patch:
            patch.setattr(index.registry, "release_generation_mutation", look)
            patch.setattr(index.manager, "_rebuild_checkpoint", stop)
            if end == "semantic work failed":
                _break_semantics(patch, "embedding")
                return index.manager.sync_repository_index(index.repo_id)
            return index.manager.sync_repository_index(index.repo_id, force_full=True)

    if killed:
        assert _in_another_process(index, build) == 41
    elif end == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            build()
    else:
        assert build().previous_generation_serving
    if not killed:
        assert seen == [(RepositoryReadinessState.READY, True)] * 2
        assert not (index.repo / ".mcp-index" / "rebuild-owner.json").exists()
    assert _state(index) == RepositoryReadinessState.READY

    # No full build follows, and nothing is embedded again.
    index.written.clear()
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "up_to_date", result.error
    _add(index, "zebra")
    result = index.manager.sync_repository_index(index.repo_id, require_auto_sync=True)
    assert result.action == "incremental_update", result.error
    assert result.semantic_incomplete is None
    assert "zebra.py" in index.written and "pad1.py" not in index.written
