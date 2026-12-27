"""``mcp-index repository summarize``: resumable summary prefill (#121).

Every summarizer here is a loopback double patched over the provider call; no
test reaches the network or a Qdrant server (the staged rebuild uses the
generation's local-mode vector store, as the other staged-rebuild tests do).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mcp_server.cli import repository_commands
from mcp_server.cli.repository_commands import repository
from mcp_server.config.settings import Settings
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexing import summarization
from mcp_server.setup.semantic_preflight import EnrichmentModelResolution
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from tests.test_embedding_provenance import _FakeProvenanceProvider, _openai_response, _profile
from tests.test_git_index_manager import _make_git_repo

_SOURCES = {
    "alpha.py": (
        "def alpha_one(x):\n    return x + 1\n\n\n"
        "def alpha_two(y):\n    return y * 2\n\n\n"
        "class AlphaThing:\n    def method(self):\n        return 'alpha'\n"
    ),
    "beta.py": (
        "def beta_one(items):\n    return [i for i in items if i]\n\n\n"
        "def beta_two(text):\n    return text.upper()\n"
    ),
    "gamma.py": "def gamma(value):\n    return str(value)\n",
}


def _profile_payload(*, enrichment: bool = True) -> str:
    payload = _profile().to_dict()
    if enrichment:
        payload.setdefault("build_metadata", {}).update(
            {
                # Discard port: a call that escaped the loopback double fails fast.
                "enrichment_api_base": "http://127.0.0.1:9/v1",
                "enrichment_model_name": "fixture-summarizer",
            }
        )
    return json.dumps({"fixture": payload})


def _settings(*, enrichment: bool = True) -> Settings:
    return Settings(
        semantic_search_enabled=True,
        semantic_default_profile="fixture",
        semantic_profiles_json=_profile_payload(enrichment=enrichment),
    )


class _LoopbackSummarizer:
    """Stands in for the profile endpoint and records every summary call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.on_call = None
        self.delay_seconds = 0.0
        # Which chunk IDs the "provider" answers for; default: all requested.
        self.answer = None
        # Text for a single-chunk request, which names no chunk ID; default: the same body.
        self.single = None

    async def __call__(self, writer, system, prompt, *, max_tokens=150):
        chunk_ids = re.findall(r"^chunk_id: (.+)$", prompt, flags=re.MULTILINE)
        self.calls.append(chunk_ids)
        if self.on_call is not None:
            self.on_call(len(self.calls))
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if not chunk_ids and self.single is not None:
            return self.single, "fixture-summarizer"
        answered = self.answer(chunk_ids) if self.answer is not None else chunk_ids
        body = {
            "summaries": [
                {"chunk_id": cid, "summary": f"Summary of {cid}. It is synthetic."}
                for cid in answered
            ]
        }
        return json.dumps(body), "fixture-summarizer"

    @property
    def requested(self) -> list[str]:
        return [cid for call in self.calls for cid in call]


@pytest.fixture
def prefill(tmp_path, monkeypatch, capsys):
    def unexpected_provider(*args, **kwargs):
        pytest.fail("Repository prefill must use only the loopback summarizer")

    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", unexpected_provider)
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", unexpected_provider)
    for method in ("_call_cerebras_api", "_call_anthropic_api", "_call_openai_api"):
        monkeypatch.setattr(summarization.ChunkWriter, method, unexpected_provider)

    repo = _make_git_repo(tmp_path)
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n")
    for name, text in _SOURCES.items():
        (repo / name).write_text(text)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "sources"], cwd=repo, check=True)
    monkeypatch.setenv("MCP_INDEX_STORAGE_PATH", str(tmp_path / "indexes"))
    monkeypatch.setenv("MCP_ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("MCP_ENABLE_MULTI_REPO", "false")
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    settings = _settings()
    monkeypatch.setattr("mcp_server.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr("mcp_server.config.settings.reload_settings", lambda: settings)
    monkeypatch.setattr("mcp_server.utils.semantic_indexer_registry.get_settings", lambda: settings)
    monkeypatch.setattr(
        "mcp_server.dispatcher.dispatcher_enhanced.reload_settings", lambda: settings
    )
    monkeypatch.setattr(repository_commands, "reload_settings", lambda: settings)
    monkeypatch.setattr(
        summarization,
        "resolve_enrichment_model",
        lambda **kw: EnrichmentModelResolution(
            configured_model=kw["configured_model"],
            effective_model=kw["configured_model"],
            resolution_strategy="configured",
        ),
    )
    summarizer = _LoopbackSummarizer()
    monkeypatch.setattr(
        summarization.ChunkWriter,
        "_call_profile_api",
        lambda self, system, prompt, **kw: summarizer(self, system, prompt, **kw),
    )

    registry = RepositoryRegistry(tmp_path / "registry.json")
    repo_id = registry.register_repository(str(repo))
    # The command builds its own registry, as a separate CLI process would.
    monkeypatch.setattr(
        repository_commands,
        "RepositoryRegistry",
        lambda: RepositoryRegistry(tmp_path / "registry.json"),
    )
    dispatcher = EnhancedDispatcher(
        plugins=[],
        enable_advanced_features=False,
        use_plugin_factory=False,
        semantic_search_enabled=False,
        memory_aware=False,
        multi_repo_enabled=False,
    )
    manager = GitAwareIndexManager(registry, dispatcher)
    lexical = manager.rebuild_repository_index(repo_id)
    assert lexical.action == "full_index", lexical.error
    ReadinessClassifier.clear_index_inspection_cache()
    try:
        yield {
            "repo": repo,
            "repo_id": repo_id,
            "registry": registry,
            "manager": manager,
            "settings": settings,
            "summarizer": summarizer,
            "tmp_path": tmp_path,
            "monkeypatch": monkeypatch,
            "capsys": capsys,
        }
    finally:
        dispatcher.shutdown()
        if manager.store_registry is not None:
            manager.store_registry.shutdown()


def _index_path(ctx) -> Path:
    return Path(ctx["registry"].get(ctx["repo_id"]).index_path)


def _chunk_ids(ctx) -> set[str]:
    with closing(sqlite3.connect(_index_path(ctx))) as conn:
        return {row[0] for row in conn.execute("SELECT chunk_id FROM code_chunks")}


def _summaries(ctx) -> dict[str, tuple]:
    with closing(sqlite3.connect(_index_path(ctx))) as conn:
        return {
            row[0]: row[1:]
            for row in conn.execute(
                "SELECT chunk_hash, summary_text, is_authoritative, profile_id, "
                "prompt_fingerprint FROM chunk_summaries"
            )
        }


def _summarize(ctx, *args: str, selector: str | None = None, as_json: bool = True):
    """Run the command in-process.

    Live logging (``-o log_cli=true``) resets ``sys.stdout`` around every record
    and so defeats ``CliRunner``'s stream swap; fixture capture (``capsys``) is
    restored correctly, so the command runs under it.
    """
    capsys = ctx["capsys"]
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        repository.main(
            ["summarize", selector or str(ctx["repo"]), *(["--json"] if as_json else []), *args],
            prog_name="repository",
        )
    out, err = capsys.readouterr()
    code = exited.value.code
    result = SimpleNamespace(
        exit_code=code if isinstance(code, int) else (0 if code is None else 1),
        stdout=out,
        stderr=err,
        output=out + err,
    )
    payload = json.loads(out) if as_json and out.strip() else None
    return result, payload


def _contract(ctx) -> dict:
    manager = ctx["manager"]
    store = manager._resolve_ctx(ctx["repo_id"]).sqlite_store
    return manager.dispatcher.get_semantic_summary_contract(
        RepoContext(ctx["repo_id"], store, ctx["repo"], "main", ctx["registry"].get(ctx["repo_id"]))
    )


def _semantic_force_full(ctx):
    """Run `repository sync --force-full` with semantic search enabled."""
    from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry

    manager = ctx["manager"]
    provider = _FakeProvenanceProvider(_openai_response)
    ctx["monkeypatch"].setattr(
        "mcp_server.utils.semantic_indexer.create_embedding_provider", lambda **kw: provider
    )
    ctx["monkeypatch"].setattr(
        "mcp_server.setup.semantic_preflight.run_semantic_preflight",
        MagicMock(side_effect=AssertionError("Unowned global backend probe")),
    )
    manager.dispatcher._semantic_enabled = True
    manager.dispatcher._semantic_registry = SemanticIndexerRegistry(ctx["registry"])
    rebuilt = manager.sync_repository_index(
        ctx["repo_id"], force_full=True, reason="operator requested --force-full"
    )
    return rebuilt, provider


def test_staged_rebuild_without_prefill_calls_the_summarizer(prefill):
    """Control for the reuse proof: the loopback summarizer is on the staged path."""
    ctx = prefill
    chunks = _chunk_ids(ctx)

    rebuilt, _provider = _semantic_force_full(ctx)

    assert rebuilt.action == "full_index", (rebuilt.error, rebuilt.semantic)
    assert sorted(ctx["summarizer"].requested) == sorted(chunks)
    assert rebuilt.semantic["summaries_written"] == len(chunks)


def test_prefilled_summaries_are_reused_by_the_next_staged_rebuild(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)
    assert len(chunks) >= 5
    assert _summaries(ctx) == {}

    result, payload = _summarize(ctx)

    assert result.exit_code == 0, result.output
    assert payload["status"] == "complete"
    assert payload["stop_reason"] == "drained"
    assert payload["written"] == len(chunks)
    assert payload["remaining_at_start"] == len(chunks)
    assert payload["remaining"] == 0
    assert payload["elapsed_seconds"] >= 0
    contract = _contract(ctx)
    assert payload["profile_id"] == contract["profile_id"] == "fixture"
    assert payload["prompt_fingerprint"] == contract["prompt_fingerprint"]
    prefilled = _summaries(ctx)
    assert set(prefilled) == chunks
    # Same provenance the staged build checks in prepare_generation.
    assert {row[1:] for row in prefilled.values()} == {
        (1, contract["profile_id"], contract["prompt_fingerprint"])
    }
    assert sorted(ctx["summarizer"].requested) == sorted(chunks)
    generation_before = ctx["registry"].get(ctx["repo_id"]).index_generation

    # Now the operator's `repository sync --force-full` with semantic on.
    ctx["summarizer"].calls.clear()
    manager = ctx["manager"]
    rebuilt, provider = _semantic_force_full(ctx)

    assert rebuilt.action == "full_index", (rebuilt.error, rebuilt.semantic)
    assert ctx["summarizer"].calls == []  # zero new summary calls
    assert rebuilt.semantic["summaries_written"] == 0
    assert provider.calls  # it went straight to embedding
    info = ctx["registry"].get(ctx["repo_id"])
    assert info.index_generation != generation_before
    assert _chunk_ids(ctx) == chunks
    assert _summaries(ctx) == prefilled
    published = manager._resolve_ctx(ctx["repo_id"])
    semantic = ReadinessClassifier.classify_semantic_registered(
        published.registry_entry, published.sqlite_store
    )
    assert semantic.ready, semantic.to_dict()


def test_imported_history_leaves_semantic_readiness_as_it_was(prefill, monkeypatch):
    from mcp_server.cli import history_commands
    from mcp_server.core.repo_resolver import RepoResolver
    from mcp_server.indexing.github_issues import GitHubIssueFetchOptions
    from tests.test_history_issue_cli import _issue

    ctx = prefill
    manager, repo_id = ctx["manager"], ctx["repo_id"]

    def readiness():
        ReadinessClassifier.clear_index_inspection_cache()
        published = manager._resolve_ctx(repo_id)
        return ReadinessClassifier.classify_semantic_registered(
            published.registry_entry, published.sqlite_store
        )

    rebuilt, _provider = _semantic_force_full(ctx)
    assert rebuilt.action == "full_index", (rebuilt.error, rebuilt.semantic)
    before = readiness()
    assert before.ready, before.to_dict()

    monkeypatch.setattr(history_commands, "fetch_github_issues", lambda _: [_issue(7, "token")])
    client = SimpleNamespace(repo_resolver=RepoResolver(ctx["registry"], manager.store_registry))
    client.repo_resolver._index_manager = manager
    monkeypatch.setattr("mcp_server.client.open_client", lambda **_: nullcontext(client))
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(ctx["registry"].registry_path))
    monkeypatch.chdir(ctx["repo"])
    assert history_commands._import_history(GitHubIssueFetchOptions(repo="owner/repo"))["stored"]
    assert any(chunk.startswith("history:") for chunk in _chunk_ids(ctx))

    # Nothing uses a summary of an imported issue, so none is made.
    ctx["summarizer"].calls.clear()
    result, _payload = _summarize(ctx)
    assert result.exit_code == 0, result.output
    assert ctx["summarizer"].calls == []
    assert not any(chunk.startswith("history:") for chunk in _summaries(ctx))

    after = readiness()
    assert after.ready, after.to_dict()
    # Every generation has its own collection; the counts stay the same.
    assert after.evidence == {**before.evidence, "collection": after.evidence["collection"]}

    # A source chunk without its summary or vector still counts.
    ordinary = min(chunk for chunk in _chunk_ids(ctx) if not chunk.startswith("history:"))
    store = manager._resolve_ctx(repo_id).sqlite_store
    for table, column in (("semantic_points", "chunk_id"), ("chunk_summaries", "chunk_hash")):
        with store._get_connection() as conn:
            conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (ordinary,))
        assert not readiness().ready


def test_documented_first_build_survives_a_commit_and_a_stopped_build(prefill, monkeypatch):
    """The steps of "Large First Semantic Build" in docs/guides/semantic-onboarding.md."""
    ctx = prefill
    manager, summarizer = ctx["manager"], ctx["summarizer"]

    def text_only_sync():
        manager.dispatcher._semantic_enabled = False
        ctx["settings"].semantic_search_enabled = False
        synced = manager.sync_repository_index(ctx["repo_id"])
        ctx["settings"].semantic_search_enabled = True
        ReadinessClassifier.clear_index_inspection_cache()
        assert synced.action != "failed", synced.error

    # Step 3, window one: everything is summarized. Then a commit changes one file.
    result, payload = _summarize(ctx)
    assert payload["remaining"] == 0, result.output
    (ctx["repo"] / "gamma.py").write_text("def gamma(value):\n    return 'changed'\n")
    subprocess.run(["git", "commit", "-qam", "between windows"], cwd=ctx["repo"], check=True)
    text_only_sync()

    # Window two only needs the changed file.
    summarizer.calls.clear()
    result, payload = _summarize(ctx)
    assert payload["remaining"] == 0, result.output
    prefilled = _summaries(ctx)
    assert set(prefilled) == _chunk_ids(ctx)
    assert summarizer.requested
    with closing(sqlite3.connect(_index_path(ctx))) as conn:
        changed = {
            row[0]
            for row in conn.execute(
                "SELECT c.chunk_id FROM code_chunks c JOIN files f ON c.file_id = f.id "
                "WHERE f.relative_path = 'gamma.py'"
            )
        }
    assert set(summarizer.requested) <= changed

    # Step 4 stops at the stage limit and says which setting to raise.
    summarizer.calls.clear()
    monkeypatch.setenv("SEMANTIC_STAGE_TIMEOUT_SECONDS", "0.000001")
    stopped, _provider = _semantic_force_full(ctx)
    assert stopped.action == "full_index"
    assert "SEMANTIC_STAGE_TIMEOUT_SECONDS" in stopped.semantic_incomplete["error"]

    # Recovery keeps the summaries, and the build then finishes with more time.
    text_only_sync()
    result, payload = _summarize(ctx)
    assert payload["remaining"] == 0, result.output
    assert _summaries(ctx) == prefilled
    monkeypatch.setenv("SEMANTIC_STAGE_TIMEOUT_SECONDS", "14400")
    rebuilt, provider = _semantic_force_full(ctx)
    assert rebuilt.action == "full_index", (rebuilt.error, rebuilt.semantic)
    assert provider.calls
    assert summarizer.calls == []


_INSTALLED_CLI = """
from mcp_server.config import settings
from mcp_server.indexing import summarization
from mcp_server.utils import semantic_indexer
from tests.test_embedding_provenance import _FakeProvenanceProvider, _openai_response

settings._find_profiles_yaml = lambda: None  # a wheel contains no profile file


async def generate(self, file_id, file_path, file_content, chunks, *_args):
    return tuple(
        summarization.GeneratedSummary(c["chunk_id"], "Synthetic summary.", "fixture", "fixture")
        for c in chunks
    )


summarization.FileBatchSummarizer._generate = generate
summarization.ChunkWriter.can_summarize = lambda self: True
semantic_indexer.create_embedding_provider = lambda **kw: _FakeProvenanceProvider(_openai_response)

from mcp_server.cli import cli

cli()
"""


def test_text_only_sync_keeps_summaries_without_a_profile_file(tmp_path):
    """The documented recovery through the real commands and environment variables.

    With no profile file and no SEMANTIC_DEFAULT_PROFILE, the default ``oss_high``
    resolves to ``legacy-default``. A text-only build has to resolve it as well.
    """
    repo = _make_git_repo(tmp_path)
    (repo / ".git" / "info" / "exclude").write_text("/.mcp-index/\n")
    for name, text in _SOURCES.items():
        (repo / name).write_text(text)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "sources"], cwd=repo, check=True)
    registry = tmp_path / "registry.json"
    unset = {
        "MCP_DEPLOYMENT_PROFILE",
        "MCP_PROFILES_PATH",
        "QDRANT_URL",
        "SEMANTIC_DEFAULT_PROFILE",
        "SEMANTIC_PROFILES_JSON",
        "SEMANTIC_SUMMARY_PASS_BUDGET",
    }
    env = {key: value for key, value in os.environ.items() if key not in unset}
    env.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        MCP_REPO_REGISTRY=str(registry),
        MCP_INDEX_STORAGE_PATH=str(tmp_path / "indexes"),
        MCP_ALLOWED_ROOTS=str(tmp_path),
        QDRANT_USE_SERVER="false",
        SEMANTIC_AUTOSTART_QDRANT="false",
    )

    def command(*args, semantic="false", **extra):
        return subprocess.run(
            [sys.executable, "-c", _INSTALLED_CLI, "repository", *args],
            cwd=repo,
            env={**env, "SEMANTIC_SEARCH_ENABLED": semantic, **extra},
            capture_output=True,
            text=True,
            timeout=120,
        )

    def succeed(*args):
        done = command(*args)
        assert done.returncode == 0, done.stdout + done.stderr

    def summaries():
        (info,) = json.loads(registry.read_text()).values()
        with closing(sqlite3.connect(info["index_path"])) as conn:
            return set(conn.execute("SELECT chunk_hash, profile_id FROM chunk_summaries"))

    succeed("register", str(repo))
    succeed("sync")
    succeed("summarize", str(repo))
    prefilled = summaries()
    assert {profile for _chunk, profile in prefilled} == {"legacy-default"}

    stopped = command(
        "sync", "--force-full", semantic="true", SEMANTIC_STAGE_TIMEOUT_SECONDS="0.000001"
    )
    assert "SEMANTIC_STAGE_TIMEOUT_SECONDS" in stopped.stderr, stopped.stdout + stopped.stderr

    succeed("sync")
    assert summaries() == prefilled
    kept = command("sync", "--force-full")
    assert summaries() == prefilled
    assert kept.returncode == 0 and "saved summaries" not in kept.stderr

    # With other settings they are dropped, and the command says so.
    other = {
        "provider": "voyage",
        "model_name": "fixture",
        "model_version": "1",
        "vector_dimension": 1024,
        "distance_metric": "cosine",
        "normalization_policy": "provider-default",
        "chunk_schema_version": "2.0",
        "chunker_version": "fixture",
    }
    dropped = command(
        "sync",
        "--force-full",
        SEMANTIC_PROFILES_JSON=json.dumps({"other": other}),
        SEMANTIC_DEFAULT_PROFILE="other",
    )
    assert dropped.returncode == 0, dropped.stdout + dropped.stderr
    assert summaries() == set()
    assert f"drops {len(prefilled)} saved summaries of unchanged files" in dropped.stderr
    assert "from semantic profile 'legacy-default', not 'other'" in dropped.stderr


def test_broken_profile_file_does_not_stop_an_incremental_text_only_sync(prefill, caplog):
    ctx = prefill
    broken = ctx["tmp_path"] / "broken-profiles.yaml"
    broken.write_text("profiles: [unclosed\n")
    ctx["monkeypatch"].setenv("MCP_PROFILES_PATH", str(broken))
    ctx["settings"].semantic_profiles_json = None
    ctx["settings"].semantic_search_enabled = False
    (ctx["repo"] / "gamma.py").write_text("def gamma(value):\n    return 'changed'\n")
    subprocess.run(["git", "commit", "-qam", "small change"], cwd=ctx["repo"], check=True)

    synced = ctx["manager"].sync_repository_index(ctx["repo_id"])

    assert synced.action == "incremental_update", synced.error
    ReadinessClassifier.clear_index_inspection_cache()
    published = ctx["registry"].get(ctx["repo_id"])
    assert ReadinessClassifier.classify_registered(published).ready
    assert f"(ParserError); check {broken}" in caplog.text

    # A semantic build publishes its text too, but guesses no profile and embeds nothing.
    ctx["settings"].semantic_search_enabled = True
    built, provider = _semantic_force_full(ctx)
    assert built.action == "full_index", built.error
    assert built.semantic_incomplete["stage"] == "settings"
    assert "(ParserError)" in built.semantic_incomplete["error"]
    assert ctx["registry"].get(ctx["repo_id"]).index_profile == published.index_profile
    assert not provider.calls


def test_limit_windows_resume_with_only_the_missing_chunks(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)

    first, first_payload = _summarize(ctx, "--limit", "2")
    assert first.exit_code == 0, first.output
    assert first_payload["status"] == "partial"
    assert first_payload["stop_reason"] == "limit"
    assert first_payload["written"] == 2
    assert first_payload["remaining"] == len(chunks) - 2
    assert len(_summaries(ctx)) == 2
    assert "written 2, remaining" in first.stderr

    second, second_payload = _summarize(ctx)
    assert second.exit_code == 0, second.output
    assert second_payload["status"] == "complete"
    assert second_payload["remaining_at_start"] == len(chunks) - 2
    assert second_payload["written"] == len(chunks) - 2
    assert set(_summaries(ctx)) == chunks
    # No chunk was sent to the summarizer twice across the two windows.
    requested = ctx["summarizer"].requested
    assert sorted(requested) == sorted(chunks)

    third, third_payload = _summarize(ctx)
    assert third.exit_code == 0, third.output
    assert third_payload["written"] == 0
    assert third_payload["remaining"] == 0
    assert len(ctx["summarizer"].requested) == len(chunks)


def test_max_seconds_closes_the_window_between_calls(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)
    ctx["summarizer"].delay_seconds = 0.6

    result, payload = _summarize(ctx, "--max-seconds", "0.25")

    assert result.exit_code == 0, result.output
    assert payload["status"] == "partial"
    assert payload["stop_reason"] == "max_seconds"
    # The call in flight when the window closed finished and was kept.
    assert len(ctx["summarizer"].calls) == 1
    assert payload["written"] == len(ctx["summarizer"].calls[0]) > 0
    assert payload["remaining"] == len(chunks) - payload["written"]
    assert len(_summaries(ctx)) == payload["written"]


def _requires_main_thread():
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers can only be installed from the main thread")


def test_ctrl_c_stops_between_calls_and_keeps_what_was_written(prefill):
    _requires_main_thread()
    ctx = prefill
    chunks = _chunk_ids(ctx)
    ctx["summarizer"].on_call = lambda n: n == 1 and os.kill(os.getpid(), signal.SIGINT)
    previous = signal.getsignal(signal.SIGINT)

    result, payload = _summarize(ctx)

    assert signal.getsignal(signal.SIGINT) is previous
    assert result.exit_code == 130, result.output
    assert payload["status"] == "interrupted"
    assert len(ctx["summarizer"].calls) == 1
    written = len(ctx["summarizer"].calls[0])
    assert payload["written"] == written > 0
    assert payload["remaining"] == len(chunks) - written
    assert len(_summaries(ctx)) == written

    rerun, rerun_payload = _summarize(ctx)
    assert rerun.exit_code == 0, rerun.output
    assert rerun_payload["written"] == len(chunks) - written
    assert set(_summaries(ctx)) == chunks


def test_second_ctrl_c_aborts_the_call_without_partial_rows(prefill):
    _requires_main_thread()
    ctx = prefill
    chunks = _chunk_ids(ctx)

    def interrupt_twice(n):
        if n == 1:
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGINT)

    ctx["summarizer"].on_call = interrupt_twice

    result, payload = _summarize(ctx)

    assert result.exit_code == 130, result.output
    assert payload["status"] == "interrupted"
    assert payload["written"] == 0
    assert payload["remaining"] == len(chunks)
    assert _summaries(ctx) == {}


def _assert_refused(ctx, result, payload, reason):
    assert result.exit_code == 1, result.output
    assert payload["status"] == "refused"
    assert payload["reason"] == reason
    assert payload["message"]
    assert ctx["summarizer"].calls == []
    assert _summaries(ctx) == {}


def test_refuses_an_unregistered_repository(prefill):
    result, payload = _summarize(prefill, selector="no-such-repo")
    _assert_refused(prefill, result, payload, "repository_not_registered")


def test_refuses_a_repository_that_is_not_ready(prefill):
    ctx = prefill
    (ctx["repo"] / "delta.py").write_text("def delta():\n    return 4\n")
    subprocess.run(["git", "add", "delta.py"], cwd=ctx["repo"], check=True)
    subprocess.run(["git", "commit", "-qm", "unsynced"], cwd=ctx["repo"], check=True)
    ReadinessClassifier.clear_index_inspection_cache()

    result, payload = _summarize(ctx)

    _assert_refused(ctx, result, payload, "repository_not_ready")
    assert "stale_commit" in payload["message"]
    assert payload["remediation"]


def test_refuses_when_summarization_is_not_configured(prefill):
    ctx = prefill
    unconfigured = _settings(enrichment=False)
    ctx["monkeypatch"].setattr(repository_commands, "reload_settings", lambda: unconfigured)

    result, payload = _summarize(ctx)

    _assert_refused(ctx, result, payload, "summarization_unconfigured")


def test_refuses_while_a_staged_rebuild_marker_is_recorded(prefill):
    ctx = prefill
    ctx["registry"].update_staleness_reason(ctx["repo_id"], "index_publication_pending")

    result, payload = _summarize(ctx)

    _assert_refused(ctx, result, payload, "staged_rebuild_in_progress")


@pytest.fixture
def foreign_writer(prefill):
    """Hold the repository writer lock from another process."""
    lock_path = prefill["repo"].resolve() / ".mcp-index" / "writer.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "print('held', flush=True)\n"
            "time.sleep(60)\n",
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        yield holder
    finally:
        holder.kill()
        holder.wait(timeout=10)


def test_refuses_while_another_writer_holds_the_lock(prefill, foreign_writer):
    result, payload = _summarize(prefill)
    _assert_refused(prefill, result, payload, "writer_lock_held")


def test_refuses_while_a_staged_rebuild_holds_the_lock(prefill, foreign_writer):
    ctx = prefill
    index_location = Path(ctx["registry"].get(ctx["repo_id"]).index_location)
    staging = index_location / ".current.db.staging-fixture"
    staging.mkdir()
    before = sorted(p.name for p in staging.iterdir())

    result, payload = _summarize(ctx)

    _assert_refused(ctx, result, payload, "staged_rebuild_in_progress")
    assert sorted(p.name for p in staging.iterdir()) == before


def test_window_uses_published_content_not_the_live_checkout(prefill):
    """Edits and commits during a window never reach a stored summary."""
    ctx = prefill
    chunks = _chunk_ids(ctx)
    repo = ctx["repo"]
    seen: dict[str, str] = {}
    original = summarization.FileBatchSummarizer.summarize_file_chunks

    async def recording(self, file_id, file_path, file_content, chunks, *args, **kwargs):
        seen[Path(file_path).name] = file_content
        return await original(self, file_id, file_path, file_content, chunks, *args, **kwargs)

    ctx["monkeypatch"].setattr(
        summarization.FileBatchSummarizer, "summarize_file_chunks", recording
    )

    def edit_checkout(n):
        if n != 1:
            return
        # An uncommitted edit, and a new commit that moves HEAD.
        (repo / "beta.py").write_text("def beta_one(items):\n    raise RuntimeError\n")
        (repo / "gamma.py").write_text("def gamma(value):\n    return 'changed'\n")
        subprocess.run(["git", "add", "gamma.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "mid-window"], cwd=repo, check=True)

    ctx["summarizer"].on_call = edit_checkout

    result, payload = _summarize(ctx)

    assert result.exit_code == 0, result.output
    assert payload["status"] == "complete"
    assert set(_summaries(ctx)) == chunks
    assert len(ctx["summarizer"].calls) >= 3
    for name in ("alpha.py", "beta.py", "gamma.py"):
        assert seen[name] == _SOURCES[name], name


def test_unknown_chunk_ids_are_not_counted_as_written(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)
    ctx["summarizer"].answer = lambda ids: [f"{cid}-hallucinated" for cid in ids]
    ctx["summarizer"].single = ""

    result, payload = _summarize(ctx)

    assert result.exit_code == 1, result.output
    assert payload["status"] == "stalled"
    assert payload["stop_reason"] == "no_progress"
    assert payload["written"] == 0
    assert payload["remaining"] == len(chunks)
    assert _summaries(ctx) == {}

    limited, limited_payload = _summarize(ctx, "--limit", "2")
    assert limited.exit_code == 1, limited.output
    assert limited_payload["status"] == "stalled"
    assert limited_payload["written"] == 0
    assert _summaries(ctx) == {}


@pytest.mark.parametrize("as_json", [True, False])
def test_call_time_limit_names_the_setting(prefill, as_json):
    ctx = prefill
    ctx["summarizer"].delay_seconds = 5
    ctx["monkeypatch"].setattr(
        summarization.FileBatchSummarizer, "_repo_scope_call_timeout_seconds", lambda self: 0.05
    )

    result, payload = _summarize(ctx, as_json=as_json)

    assert result.exit_code == 1, result.output
    if as_json:
        assert payload["blocked_call_reason"] == "timeout"
        message = payload["remediation"]
    else:
        message = result.output
    assert "Check the summarization endpoint" in message
    assert "`timeout_s` under profiles.fixture.summarization" in message
    # This fixture's profile comes from the variable, where the limit cannot be set.
    assert "instead of SEMANTIC_PROFILES_JSON" in message


def test_written_counts_only_stored_summaries(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)
    # Each call answers its first chunk plus one unknown ID.
    ctx["summarizer"].answer = lambda ids: [ids[0], "not-a-chunk"]

    result, payload = _summarize(ctx)

    assert result.exit_code == 0, result.output
    assert payload["status"] == "complete"
    assert payload["written"] == len(chunks)
    assert payload["passes"] > 1
    assert set(_summaries(ctx)) == chunks


def test_republished_index_aborts_between_passes(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)
    ctx["summarizer"].answer = lambda ids: ids[:1]

    def republish(n):
        if n == 1:
            ctx["registry"].update_indexed_commit(ctx["repo_id"], "f" * 40)

    ctx["summarizer"].on_call = republish

    result, payload = _summarize(ctx)

    assert result.exit_code == 1, result.output
    assert payload["status"] == "aborted"
    assert payload["stop_reason"] == "published_index_changed"
    # update_indexed_commit also mints a new index generation.
    assert payload["detail"] == "the published generation changed"
    assert payload["passes"] == 1
    stored = _summaries(ctx)
    assert 0 < len(stored) == payload["written"] < len(chunks)


def test_interrupt_while_storing_keeps_no_part_of_the_batch(prefill):
    _requires_main_thread()
    ctx = prefill
    from mcp_server.storage.sqlite_store import SQLiteStore

    original = SQLiteStore.store_chunk_summary
    stores = []

    def store_then_interrupt(self, *args, **kwargs):
        stored = original(self, *args, **kwargs)
        stores.append(args[0] if args else kwargs.get("chunk_hash"))
        if len(stores) == 1:
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGINT)
        return stored

    ctx["monkeypatch"].setattr(SQLiteStore, "store_chunk_summary", store_then_interrupt)

    result, payload = _summarize(ctx)

    assert result.exit_code == 130, result.output
    assert payload["status"] == "interrupted"
    assert len(stores) == 1  # one row was stored inside the batch transaction
    assert len(ctx["summarizer"].calls[0]) > 1
    assert payload["written"] == 0
    assert _summaries(ctx) == {}


def test_unregister_during_the_final_pass_aborts_instead_of_completing(prefill):
    ctx = prefill
    chunks = _chunk_ids(ctx)

    def unregister(n):
        if n == 1:
            assert ctx["registry"].unregister_repository(ctx["repo_id"])

    ctx["summarizer"].on_call = unregister

    result, payload = _summarize(ctx)

    # The single pass drained every chunk, but the repository went away.
    assert result.exit_code == 1, result.output
    assert payload["status"] == "aborted"
    assert payload["stop_reason"] == "published_index_changed"
    assert payload["detail"] == "the repository was unregistered"
    assert payload["remaining"] == 0
    assert payload["written"] == len(chunks)


def test_reregistration_during_a_limit_pass_aborts_instead_of_partial(prefill):
    ctx = prefill

    def reregister(n):
        if n == 1:
            assert ctx["registry"].unregister_repository(ctx["repo_id"])
            assert ctx["registry"].register_repository(str(ctx["repo"])) == ctx["repo_id"]

    ctx["summarizer"].on_call = reregister

    result, payload = _summarize(ctx, "--limit", "2")

    assert result.exit_code == 1, result.output
    assert payload["status"] == "aborted"
    assert payload["detail"] == "the repository registration changed"
    assert payload["written"] == 2


def test_zero_pass_window_still_rechecks_the_registry(prefill, monkeypatch):
    ctx = prefill
    calls = []

    def changed(*_args, **_kwargs):
        calls.append(1)
        return "the repository registration changed"

    # The window closes before the first pass, so no pass recheck runs; the
    # command must still check the registry before reporting success.
    monkeypatch.setattr(repository_commands, "_published_index_change", changed)
    # A window this short has always closed by the time the loop first checks it.
    result, payload = _summarize(ctx, "--max-seconds", "0.000000001")

    assert result.exit_code == 1, result.output
    assert payload["status"] == "aborted"
    assert payload["detail"] == "the repository registration changed"
    assert calls
    assert ctx["summarizer"].calls == []


def _fail_first_batch(on_failure=None):
    """Fail the first (batch) call so summarize_file_chunks takes its fallback."""

    def on_call(n):
        if n == 1:
            if on_failure is not None:
                on_failure()
            raise RuntimeError("batch endpoint failed")

    return on_call


def test_failed_batch_falls_back_to_per_chunk_calls_without_a_stop(prefill):
    """Control: the per-chunk fallback is reachable through the loopback."""
    ctx = prefill
    ctx["summarizer"].on_call = _fail_first_batch()

    result, payload = _summarize(ctx, "--limit", "3")

    assert result.exit_code == 0, result.output
    # One failed batch call, then per-chunk calls (prompts without chunk_id lines).
    assert len(ctx["summarizer"].calls) > 1
    assert ctx["summarizer"].calls[1] == []
    assert payload["written"] >= 1


def test_stop_during_a_failed_batch_starts_no_per_chunk_calls(prefill):
    _requires_main_thread()
    ctx = prefill
    chunks = _chunk_ids(ctx)
    ctx["summarizer"].on_call = _fail_first_batch(lambda: os.kill(os.getpid(), signal.SIGINT))

    result, payload = _summarize(ctx)

    assert result.exit_code == 130, result.output
    assert payload["status"] == "interrupted"
    assert len(ctx["summarizer"].calls) == 1  # no per-chunk fallback call started
    assert payload["written"] == 0
    assert payload["remaining"] == len(chunks)
    assert _summaries(ctx) == {}


def test_window_closing_during_a_failed_batch_starts_no_per_chunk_calls(prefill):
    ctx = prefill

    def slow_then_fail(n):
        if n == 1:
            import time

            time.sleep(0.6)
            raise RuntimeError("batch endpoint failed")

    ctx["summarizer"].on_call = slow_then_fail

    result, payload = _summarize(ctx, "--max-seconds", "0.25")

    assert result.exit_code == 0, result.output
    assert payload["status"] == "partial"
    assert payload["stop_reason"] == "max_seconds"
    assert len(ctx["summarizer"].calls) == 1
    assert payload["written"] == 0


def test_duplicate_generation_ids_never_consume_the_prefill_budget(prefill):
    ctx = prefill
    ctx["summarizer"].answer = lambda ids: [ids[0], ids[0], "foreign"]
    ctx["summarizer"].single = ""
    result, payload = _summarize(ctx, "--limit", "2")
    assert result.exit_code == 1
    assert payload["stop_reason"] == "no_progress"
    assert payload["written"] == 0
    assert _summaries(ctx) == {}
    # Recovery asks once for each chunk within the limit, and for no other chunk.
    assert [len(call) for call in ctx["summarizer"].calls] == [2, 0, 0]
