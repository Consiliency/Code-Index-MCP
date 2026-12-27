"""A semantic profile that is switched off, or whose summaries are, sends no code to a model."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.artifacts.semantic_profiles import SemanticProfileRegistry
from mcp_server.cli import tool_handlers
from mcp_server.config.settings import Settings
from mcp_server.dispatcher.dispatcher_enhanced import SemanticSearchFailure
from mcp_server.indexing import summarization
from mcp_server.indexing.summarization import (
    ComprehensiveChunkWriter,
    FileBatchSummarizer,
    LazyChunkWriter,
)
from mcp_server.setup import semantic_preflight
from mcp_server.setup.semantic_preflight import ServiceStatus, run_semantic_preflight
from tests.test_repository_summarize import (  # noqa: F401
    _chunk_ids,
    _semantic_force_full,
    _summaries,
    _summarize,
    prefill,
)
from tests.test_summarization import _seed_chunk_summary_tables

_BUNDLED = Path(__file__).parents[1] / "code-index-mcp.profiles.yaml"
_YAML = """
profiles:
  local:
    provider: openai_compatible
    serving: {{vllm: {{base_url: "http://127.0.0.1:9/embed"}}}}
    model: {{name: embedder, output_dimension: 2}}
    summarization:
      model_name: chat
      base_url: http://127.0.0.1:9/v1
      {switch}
"""
_EMBEDDING = "http://127.0.0.1:9/embed"
_KEYS = ("CEREBRAS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")


def _json_profile(**summaries) -> str:
    return json.dumps(
        {
            "local": {
                "provider": "openai_compatible",
                "model_name": "embedder",
                "model_version": "1",
                "vector_dimension": 2,
                "distance_metric": "cosine",
                "normalization_policy": "provider-default",
                "chunk_schema_version": "1",
                "chunker_version": "fixture",
                "build_metadata": {
                    "embedding_api_base": "http://127.0.0.1:9/embed",
                    "enrichment_api_base": "http://127.0.0.1:9/v1",
                    "enrichment_model_name": "chat",
                },
                **summaries,
            }
        }
    )


def _yaml_settings(tmp_path, monkeypatch, switch: str, *, text: str | None = None) -> Settings:
    path = tmp_path / "profiles.yaml"
    path.write_text(text or _YAML.format(switch=switch))
    monkeypatch.setenv("MCP_PROFILES_PATH", str(path))
    return Settings(semantic_search_enabled=True, semantic_default_profile="local")


def _json_settings(**summaries) -> Settings:
    return Settings(
        semantic_search_enabled=True,
        semantic_default_profile="local",
        semantic_profiles_json=_json_profile(**summaries),
    )


@pytest.fixture
def settings_off(request, tmp_path, monkeypatch):
    if request.param == "json":
        return _json_settings(summarization={"enabled": False})
    if request.param == "json-plain":
        return _json_settings(summarization=False)
    if request.param == "yaml-plain":
        text = (
            _YAML.format(switch="").partition("    summarization:")[0]
            + "    summarization: false\n"
        )
        return _yaml_settings(tmp_path, monkeypatch, "", text=text)
    return _yaml_settings(tmp_path, monkeypatch, "enabled: false")


both_sources = pytest.mark.parametrize(
    "settings_off", ["yaml", "json", "yaml-plain", "json-plain"], indirect=True
)


def _config(settings: Settings) -> dict:
    return {**settings.get_profile_summarization_config("local"), "profile_id": "local"}


@pytest.fixture
def no_model(monkeypatch):
    """Every hosted key is set and the client offers sampling; any use fails the test."""

    async def used(*args, **kwargs):
        pytest.fail("Code went to a summary model")

    for name in _KEYS:
        monkeypatch.setenv(name, "synthetic-real-key")
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", used)
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", used)
    monkeypatch.setattr(summarization, "_dispatch_provider", used)
    monkeypatch.setattr(
        summarization, "resolve_enrichment_model", lambda **kw: pytest.fail("Model probe")
    )
    monkeypatch.setattr(summarization, "partition", used)
    capabilities = SimpleNamespace(sampling=object())
    return SimpleNamespace(
        client_params=SimpleNamespace(capabilities=capabilities), create_message=used
    )


@both_sources
@pytest.mark.parametrize("decisions", ["off", "enforce"])
async def test_no_route_reaches_a_summary_model(
    settings_off, no_model, tmp_path, monkeypatch, decisions
):
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", decisions)
    config = _config(settings_off)
    store, file_id = _seed_chunk_summary_tables(tmp_path / "index.db", tmp_path)
    store.close()
    chunk = {"chunk_id": "c", "content": "SOURCE", "line_start": 1, "line_end": 1}
    options = {"session": no_model, "summarization_config": config}
    batch = FileBatchSummarizer(str(tmp_path / "index.db"), None, **options)
    result = await batch.summarize_file_chunks(file_id, "a.py", "SOURCE", [chunk], persist=False)
    assert result.summaries == () and result.missing_chunk_ids == ("c",)
    assert result.blocked_call_reason == "disabled_by_profile"
    assert await batch.summarize_chunk("c", file_id, 1, 1, "s", "SOURCE") is None
    assert await batch._call_direct_api("system", "SOURCE") == (None, None)
    with pytest.raises(RuntimeError):
        await batch._call_profile_api("system", "SOURCE")
    lazy = LazyChunkWriter(str(tmp_path / "index.db"), None, **options)
    assert not lazy.can_summarize()
    refusal = lazy.refusal()
    assert "'local'" in refusal and "summarization.enabled" in refusal


@both_sources
@pytest.mark.parametrize("tool", ["write_summaries", "summarize_sample"])
async def test_tools_say_that_the_profile_switches_summaries_off(
    settings_off, no_model, tmp_path, tool
):
    lazy = LazyChunkWriter(
        str(tmp_path / "index.db"), None, no_model, summarization_config=_config(settings_off)
    )
    resolver = SimpleNamespace(
        classify=lambda _: None, resolve=lambda _: SimpleNamespace(sqlite_store=None)
    )
    answer = await getattr(tool_handlers, "handle_" + tool)(
        arguments={},
        dispatcher=None,
        repo_resolver=resolver,
        lazy_summarizer=lazy,
        current_session=no_model,
    )
    payload = json.loads(answer[0].text)
    assert payload["error"] == "Summarization not available"
    assert "switches summaries off" in payload["details"]


@pytest.mark.parametrize(
    "switch", ["", "enabled: true", "enabled:", "timeout_s: 60\n    enabled: true"]
)
def test_a_missing_or_true_switch_changes_nothing(tmp_path, monkeypatch, switch):
    settings = _yaml_settings(tmp_path, monkeypatch, switch)
    writer = ComprehensiveChunkWriter("unused.db", None, summarization_config=_config(settings))
    assert writer.can_summarize() and writer.refusal() is None
    for summaries in ({}, {"summarization": {"enabled": True}}, {"summarization": None}):
        config = _config(_json_settings(**summaries))
        assert config["base_url"] == "http://127.0.0.1:9/v1"
        assert ComprehensiveChunkWriter(
            "unused.db", None, summarization_config=config
        ).can_summarize()


@pytest.mark.parametrize(
    "value, enabled",
    [
        ('"${SUMMARIES:false}"', False),
        ('"${SUMMARIES:true}"', True),
        ('"off"', False),
        ("0", False),
        ("1", True),
        ('"flase"', False),  # Not understood, so nothing is sent.
    ],
)
def test_other_spellings_of_the_switch(tmp_path, monkeypatch, value, enabled):
    settings = _yaml_settings(tmp_path, monkeypatch, f"enabled: {value}")
    writer = ComprehensiveChunkWriter("unused.db", None, summarization_config=_config(settings))
    assert writer.can_summarize() is enabled


def test_the_switch_changes_no_fingerprint():
    """Neither that of the prompt nor that of the profile."""
    from mcp_server.artifacts.semantic_profiles import SemanticProfile

    prompts, profiles = set(), set()
    for enabled in (True, False):
        settings = _json_settings(summarization={"enabled": enabled})
        writer = ComprehensiveChunkWriter("unused.db", None, summarization_config=_config(settings))
        prompts.add(writer._prompt_fingerprint())
        payload = settings.get_semantic_profiles_config()["local"]
        profiles.add(SemanticProfile.from_dict("local", payload).compatibility_fingerprint)
    assert len(prompts) == len(profiles) == 1


@both_sources
def test_preflight_asks_no_summary_model_and_reports_the_switch(settings_off, monkeypatch):
    sent = []

    def answer(url, **kwargs):
        sent.append(url)
        return {"data": [{"embedding": [0.0, 0.0]}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", answer)
    report = run_semantic_preflight(settings_off)
    assert not [url for url in sent if "chat" in url or "/v1/models" in url]
    assert report.enrichment.status is ServiceStatus.DISABLED
    assert "switches summaries off" in report.enrichment.message
    assert not report.overall_ready and not report.can_write_semantic_vectors
    assert report.blocker.code == "summaries_disabled_by_profile"


@pytest.mark.parametrize("source", ["yaml", "json"])
def test_a_switched_off_profile_is_refused_by_name(source, tmp_path, monkeypatch):
    if source == "json":
        settings = _json_settings(enabled=False)
    else:
        text = _YAML.format(switch="enabled: true") + "    enabled: false\n"
        settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    asked = []
    monkeypatch.setattr(
        semantic_preflight, "_http_request_json", lambda url, **kwargs: asked.append(url)
    )
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    said = "'local' is switched off"
    writer = ComprehensiveChunkWriter("unused.db", None, summarization_config=_config(settings))
    assert not writer.can_summarize() and said in writer.refusal()
    report = run_semantic_preflight(settings, profile="local")
    assert said in report.profiles.message and not report.can_write_semantic_vectors
    assert not [url for url in asked if ":6333" not in url]
    with pytest.raises(ValueError, match=said):
        SemanticProfileRegistry.from_raw(settings.get_semantic_profiles_config(), "local")

    # It may stay in the settings beside a profile that is in use.
    profiles = settings.get_semantic_profiles_config()
    registry = SemanticProfileRegistry.from_raw(
        {**profiles, "other": {**profiles["local"], "enabled": True}}, "other"
    )
    assert registry.get().profile_id == "other" and set(registry.list()) == {"local", "other"}
    with pytest.raises(ValueError, match=said):
        registry.get("local")


@pytest.mark.parametrize("source", ["yaml", "json"])
@pytest.mark.parametrize("named", [False, True])
def test_preflight_sends_the_key_that_the_summary_writer_sends(
    source, named, tmp_path, monkeypatch
):
    monkeypatch.setenv("EMBEDDING_KEY", "synthetic-embedding")
    monkeypatch.setenv("SUMMARY_KEY", "synthetic-summary")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    if source == "json":
        profiles = json.loads(_json_profile())
        metadata = profiles["local"]["build_metadata"]
        metadata["embedding_api_key_env"] = "EMBEDDING_KEY"
        if named:
            metadata["enrichment_api_key_env"] = "SUMMARY_KEY"
        settings = Settings(
            semantic_search_enabled=True,
            semantic_default_profile="local",
            semantic_profiles_json=json.dumps(profiles),
        )
    else:
        text = _YAML.format(switch="api_key_env: SUMMARY_KEY" if named else "")
        text += "    auth: {api_key_env: EMBEDDING_KEY}\n"
        settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)

    keys: dict[str, set] = {"embed": set(), "summary": set()}

    def answer(url, headers=None, **kwargs):
        if ":6333" in url:
            raise OSError("no vector store")
        keys["embed" if "embeddings" in url else "summary"].add((headers or {})["Authorization"])
        return {"data": [{"id": "chat", "embedding": [0.0, 0.0]}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", answer)
    run_semantic_preflight(settings)
    writer = ComprehensiveChunkWriter("unused.db", None, summarization_config=_config(settings))
    sent = writer._profile_credential()
    assert sent == ("synthetic-summary" if named else "synthetic-openai")
    assert keys == {"embed": {"Bearer synthetic-embedding"}, "summary": {f"Bearer {sent}"}}


def _switch_off(ctx, **changes) -> None:
    profiles = json.loads(ctx["settings"].semantic_profiles_json)
    profiles["fixture"].update(changes or {"summarization": {"enabled": False}})
    ctx["settings"].semantic_profiles_json = json.dumps(profiles)


def _semantic_state(ctx):
    from mcp_server.health.repository_readiness import ReadinessClassifier

    published = ctx["manager"]._resolve_ctx(ctx["repo_id"])
    return ReadinessClassifier.classify_semantic_registered(
        published.registry_entry, published.sqlite_store
    )


def test_a_build_makes_no_summaries_and_does_not_become_ready(prefill, no_model):  # noqa: F811
    ctx = prefill
    _switch_off(ctx)
    result, payload = _summarize(ctx)
    assert result.exit_code != 0
    assert payload["status"] == "refused" and payload["reason"] == "summarization_disabled"

    built, provider = _semantic_force_full(ctx)
    assert ctx["summarizer"].calls == [] and _summaries(ctx) == {} and not provider.calls
    # The text index is still published, and it says why there are no vectors.
    assert built.action == "full_index", built.error
    assert "switches summaries off" in built.semantic_incomplete["error"]
    readiness = _semantic_state(ctx)
    assert readiness.code == "summaries_missing" and not readiness.ready
    assert "switches summaries off" in readiness.remediation


def test_existing_summaries_are_still_used(prefill):  # noqa: F811
    ctx = prefill
    result, _payload = _summarize(ctx)
    assert result.exit_code == 0, result.output
    ctx["summarizer"].calls.clear()
    _switch_off(ctx)
    built, provider = _semantic_force_full(ctx)
    assert built.action == "full_index" and provider.calls and ctx["summarizer"].calls == []
    assert set(_summaries(ctx)) == _chunk_ids(ctx)
    assert _semantic_state(ctx).ready


def test_a_switched_off_profile_leaves_text_search(prefill):  # noqa: F811
    ctx = prefill
    assert _summarize(ctx)[0].exit_code == 0
    ctx["summarizer"].calls.clear()
    _switch_off(ctx, enabled=False)
    result, payload = _summarize(ctx)
    assert result.exit_code != 0 and payload["reason"] == "summarization_disabled"

    built, provider = _semantic_force_full(ctx)
    # Every summary is there, but no chunk goes to the embedding model.
    assert ctx["summarizer"].calls == [] and not provider.calls
    assert built.action == "full_index", built.error
    readiness = _semantic_state(ctx)
    assert not readiness.ready and "'fixture' is switched off" in readiness.remediation
    store = ctx["manager"]._resolve_ctx(ctx["repo_id"]).sqlite_store
    assert store.search_code_fts("alpha_one")


@pytest.mark.parametrize("written, name", [("2026", "2026"), ("1.5", "1.5"), ("no", "False")])
@pytest.mark.parametrize("switch", ["summaries", "profile"])
def test_the_switch_works_for_an_id_that_yaml_does_not_read_as_text(
    tmp_path, monkeypatch, no_model, written, name, switch
):
    text = _YAML.format(switch="enabled: false" if switch == "summaries" else "")
    text = text.replace("  local:", f"  {written}:")
    if switch == "profile":
        text += "    enabled: false\n"
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    settings.semantic_default_profile = name
    assert settings.get_semantic_default_profile() == name
    config = settings.get_profile_summarization_config(name)
    writer = ComprehensiveChunkWriter(
        "unused.db", None, no_model, summarization_config={**config, "profile_id": name}
    )
    assert not writer.can_summarize() and f"'{name}'" in writer.refusal()
    assert config["base_url"] == "http://127.0.0.1:9/v1"


@pytest.mark.parametrize("second", ["'1'", "1", "0x1"])
def test_profiles_with_one_id_are_refused(tmp_path, monkeypatch, second):
    settings = _yaml_settings(
        tmp_path, monkeypatch, "", text=f"profiles:\n  1: {{}}\n  {second}: {{enabled: false}}\n"
    )
    for read in (
        settings.get_semantic_profiles_config,
        lambda: settings.get_profile_summarization_config("1"),
    ):
        with pytest.raises(ValueError, match="Two semantic profiles have the ID '1'"):
            read()


def test_ids_that_only_python_takes_for_one_stay_apart(tmp_path, monkeypatch):
    text = "profiles:\n  1: {}\n  true: {enabled: false}\n  1.0: {}\n"
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    profiles = settings.get_semantic_profiles_config()
    assert {key: profile.get("enabled") for key, profile in profiles.items()} == {
        "1": None,
        "True": False,
        "1.0": None,
    }


def test_an_undefined_profile_sends_nothing(tmp_path, monkeypatch, no_model):
    for settings in (_yaml_settings(tmp_path, monkeypatch, ""), _json_settings()):
        config = {**settings.get_profile_summarization_config("other"), "profile_id": "other"}
        writer = ComprehensiveChunkWriter("unused.db", None, no_model, summarization_config=config)
        assert not writer.can_summarize() and "'other' is not defined" in writer.refusal()


def test_blank_fields_count_as_not_named(tmp_path, monkeypatch):
    blank = """
profiles:
  local:
    provider: openai_compatible
    model: {name: , output_dimension: 2}
    auth: {api_key_env: }
    vector_store: {collection: , distance: }
    metadata: {chunk_schema_version: }
    summarization: {base_url: "http://127.0.0.1:9/v1", model_name: , api_key_env: }
"""
    missing = """
profiles:
  local:
    provider: openai_compatible
    model: {output_dimension: 2}
    summarization: {base_url: "http://127.0.0.1:9/v1"}
"""
    read = []
    for text in (blank, missing):
        settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
        config = settings.get_profile_summarization_config("local")
        config.pop("api_key_env", None)
        read.append((settings.get_semantic_profiles_config(), config))
    assert read[0] == read[1]
    metadata = read[0][0]["local"]["build_metadata"]
    assert metadata["openai_api_key_env"] == metadata["enrichment_api_key_env"] == "OPENAI_API_KEY"


@pytest.mark.parametrize("summaries", ["", "    summarization: true\n"])
def test_preflight_asks_no_summary_server_that_the_profile_does_not_name(
    tmp_path, monkeypatch, summaries
):
    text = _YAML.format(switch="").partition("    summarization:")[0] + summaries
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    config = _config(settings)
    assert "base_url" not in config
    asked = []

    def answer(url, **kwargs):
        asked.append(url)
        return {"data": [{"embedding": [0.0, 0.0]}]}

    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    monkeypatch.setattr(semantic_preflight, "_http_request_json", answer)
    report = run_semantic_preflight(settings)
    assert {url for url in asked if ":6333" not in url} == {f"{_EMBEDDING}/embeddings"}
    assert report.enrichment.details["failure_class"] == "enrichment_endpoint_missing"
    assert "names no summary endpoint" in report.enrichment.message


def _pairs(**metadata) -> Settings:
    profiles = json.loads(_json_profile())
    profiles["local"]["build_metadata"] = metadata
    return Settings(
        semantic_search_enabled=True,
        semantic_default_profile="local",
        semantic_profiles_json=json.dumps(profiles),
    )


@pytest.mark.parametrize(
    "metadata, asked",
    [
        (
            {"openai_api_base": "A", "openai_api_key_env": "KA", "embedding_api_base": "B"},
            {("A", "Bearer synthetic-a")},
        ),
        (
            {"openai_api_base": "A", "embedding_api_base": "B", "embedding_api_key_env": "KB"},
            set(),
        ),
        (
            {"embedding_api_base": "B", "embedding_api_key_env": "KB"},
            {("B", "Bearer synthetic-b")},
        ),
    ],
)
def test_preflight_and_indexer_take_address_and_key_from_one_pair(monkeypatch, metadata, asked):
    from mcp_server.config.settings import ModelEndpointRefused, embedding_endpoint

    servers = {"A": "http://127.0.0.1:9/a", "B": "http://127.0.0.1:9/b"}
    metadata = {key: servers.get(value, value) for key, value in metadata.items()}
    monkeypatch.setenv("KA", "synthetic-a")
    monkeypatch.setenv("KB", "synthetic-b")
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    sent = set()

    def answer(url, headers=None, **kwargs):
        if ":6333" not in url:
            sent.add((url.removesuffix("/embeddings")[-1].upper(), headers["Authorization"]))
        return {"data": [{"embedding": [0.0, 0.0]}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", answer)
    report = run_semantic_preflight(_pairs(**metadata))
    assert sent == asked
    if asked:
        address, key = embedding_endpoint(metadata)
        assert {(address[-1].upper(), f"Bearer {os.environ[key]}")} == asked
        assert report.embedding.ok
    else:
        assert report.embedding.details["failure_class"] == "model_endpoint_refused"
        with pytest.raises(ModelEndpointRefused):
            embedding_endpoint(metadata)


_ENDPOINT = "      model_name: chat\n      base_url: http://127.0.0.1:9/v1\n"


def _use_yaml(ctx, summarization: str, **more) -> None:
    """Give the profile of the fixture in a file, with this ``summarization`` section."""
    payload = json.loads(ctx["fixture_profiles"])["fixture"]
    text = f"""
profiles:
  fixture:
    provider: {payload["provider"]}
    model: {{name: {payload["model_name"]}, output_dimension: {payload["vector_dimension"]}}}
    vector_store: {{distance: {payload["distance_metric"]}}}
    summarization: {summarization}
"""
    path = ctx["tmp_path"] / "profiles.yaml"
    path.write_text(text)
    ctx["monkeypatch"].setenv("MCP_PROFILES_PATH", str(path))
    ctx["settings"].semantic_profiles_json = None


@pytest.fixture
def complete(prefill):  # noqa: F811
    """An index with every summary and vector."""
    prefill["fixture_profiles"] = prefill["settings"].semantic_profiles_json
    return prefill


def _build(ctx) -> None:
    built, provider = _semantic_force_full(ctx)
    assert built.action == "full_index" and provider.calls, built.error
    assert _semantic_state(ctx).ready
    ctx["summarizer"].calls.clear()


def _vector_links(ctx) -> int:
    store = ctx["manager"]._resolve_ctx(ctx["repo_id"]).sqlite_store
    with store._get_connection() as connection:
        return connection.execute("SELECT COUNT(*) FROM semantic_points").fetchone()[0]


def _commit(ctx, name: str, text: str) -> None:
    (ctx["repo"] / name).write_text(text)
    for command in (["add", "."], ["commit", "-qm", name]):
        subprocess.run(["git", *command], cwd=ctx["repo"], check=True, capture_output=True)


@pytest.mark.parametrize(
    "section, same_vectors",
    [
        ("\n      enabled: false\n" + _ENDPOINT, True),
        # The endpoint belongs to the identity of the vectors, and these do not name it.
        ("false", False),
        ("{enabled: false}", False),
    ],
)
def test_switching_summaries_off_keeps_the_stored_ones(complete, section, same_vectors):
    ctx = complete
    _use_yaml(ctx, "\n" + _ENDPOINT)
    _build(ctx)
    before = _summaries(ctx)
    _use_yaml(ctx, section)
    state = _semantic_state(ctx)
    assert state.ready is same_vectors and state.evidence["missing_summaries"] == 0
    built, _provider = _semantic_force_full(ctx)
    assert built.action == "full_index" and ctx["summarizer"].calls == []
    assert _summaries(ctx) == before and _semantic_state(ctx).ready
    # They are still the right ones when summaries are switched on again.
    _use_yaml(ctx, "\n" + _ENDPOINT)
    built, _provider = _semantic_force_full(ctx)
    assert built.action == "full_index" and ctx["summarizer"].calls == []
    assert _summaries(ctx) == before and _semantic_state(ctx).ready


@pytest.mark.parametrize("off", [False, {"enabled": False}])
def test_switching_summaries_off_in_json_keeps_the_vectors(complete, off):
    ctx = complete
    _build(ctx)
    links = _vector_links(ctx)
    _switch_off(ctx, summarization=off)
    assert _semantic_state(ctx).ready
    _commit(ctx, "delta.py", "def delta():\n    return 4\n")
    built = ctx["manager"].sync_repository_index(ctx["repo_id"])
    assert "switches summaries off" in built.semantic_incomplete["error"]
    assert ctx["summarizer"].calls == [] and _vector_links(ctx) == links


def test_switching_off_another_profile_keeps_the_vectors(complete):
    ctx = complete
    profiles = json.loads(ctx["fixture_profiles"])
    profiles["other"] = {**profiles["fixture"], "enabled": True}
    ctx["settings"].semantic_profiles_json = json.dumps(profiles)
    _build(ctx)
    profiles["other"]["enabled"] = False
    ctx["settings"].semantic_profiles_json = json.dumps(profiles)
    assert _semantic_state(ctx).ready


def test_an_update_with_the_profile_off_names_it_and_keeps_the_summaries(complete):
    ctx = complete
    _build(ctx)
    before = _summaries(ctx)
    _switch_off(ctx, enabled=False)
    _switch_off(ctx, enabled=True)
    assert _semantic_state(ctx).ready  # Nothing was updated meanwhile.

    _switch_off(ctx, enabled=False)
    _commit(ctx, "delta.py", "def delta():\n    return 4\n")
    built = ctx["manager"].sync_repository_index(ctx["repo_id"])
    assert "'fixture' is switched off" in built.semantic_incomplete["error"], built
    assert built.semantic_incomplete["stage"] == "settings"
    assert _vector_links(ctx) == 0 and before.items() <= _summaries(ctx).items()
    store = ctx["manager"]._resolve_ctx(ctx["repo_id"]).sqlite_store
    assert store.search_code_fts("delta")

    _switch_off(ctx, enabled=True)
    assert not _semantic_state(ctx).ready
    built = ctx["manager"].sync_repository_index(ctx["repo_id"])
    assert _semantic_state(ctx).ready, built
    # Only the new file needed a summary.
    assert set(ctx["summarizer"].requested).isdisjoint(before)


_OWN_KEY = "    auth: {api_key_env: MY_KEY}\n"
_FILE = """
profiles:
  local:
    provider: openai_compatible
    model: {name: embedder, output_dimension: 2}
"""
_SERVER = '    serving: {vllm: {base_url: "http://127.0.0.1:9/embed"}}\n'
_SUMMARY = "    summarization: {base_url: 'http://127.0.0.1:9/v1'}\n"
_SUMMARY_KEY = "    summarization: {base_url: 'http://127.0.0.1:9/v1', api_key_env: SUMMARY_KEY}\n"
_EMPTY = {"SEMANTIC_EMBEDDING_BASE_URL": "", "SEMANTIC_ENRICHMENT_BASE_URL": ""}


def _identity(settings, monkeypatch, tmp_path) -> str:
    from mcp_server.storage.store_registry import StoreRegistry
    from mcp_server.utils import semantic_indexer_registry

    monkeypatch.setattr(semantic_indexer_registry, "get_settings", lambda: settings)
    monkeypatch.setattr(StoreRegistry, "binding", staticmethod(lambda info: ()))
    monkeypatch.setattr(
        Settings, "_detect_treesitter_chunker_version", lambda self: "treesitter-chunker@test"
    )
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.delenv("QDRANT_USE_SERVER", raising=False)
    info = SimpleNamespace(
        last_indexed_commit="c",
        current_commit="c",
        tracked_branch="main",
        index_path=str(tmp_path / "index.db"),
        index_generation="g",
        index_profile="local",
        registration_id="r",
    )
    return semantic_indexer_registry.SemanticIndexerRegistry._binding(info)[-1][:16]


@pytest.mark.parametrize(
    "default, text, variables, identity",
    [
        ("oss_high", None, {}, "66a98d10946739e3"),
        ("commercial_high", None, {}, "22765bf53d6b1f49"),
        ("commercial_high", None, _EMPTY, "6f2f94b6ddfc115f"),
        ("local", _FILE + _SERVER + _OWN_KEY + _SUMMARY_KEY, {}, "0d61b02a26bd8ea2"),
        ("local", _FILE + _SERVER + _OWN_KEY + _SUMMARY, {}, "b204e30b9a4c983f"),
        ("local", _FILE + _SERVER + _OWN_KEY, {}, "8599a4b35d656eea"),
        ("local", _FILE + _SERVER + _SUMMARY, {}, "551d6acc82eaf617"),
        ("local", _FILE + _OWN_KEY, {}, "d426b6e36009c9e7"),
        ("local", _FILE + _OWN_KEY, {"OPENAI_API_BASE": ""}, "6c79e393c15fa37d"),
    ],
    ids=[
        "bundled-oss_high",
        "bundled-commercial_high",
        "bundled-with-empty-variables",
        "own-summary-key",
        "no-summary-key",
        "no-summaries",
        "no-keys",
        "no-address",
        "empty-fallback",
    ],
)
def test_vectors_of_an_earlier_version_keep_their_identity(
    tmp_path, monkeypatch, default, text, variables, identity
):
    """The values are those of commit a4a4d802. A new one makes every user embed all files again."""
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    if text is None:
        monkeypatch.setenv("MCP_PROFILES_PATH", str(_BUNDLED))
    else:
        _yaml_settings(tmp_path, monkeypatch, "", text=text)
    settings = Settings(
        semantic_default_profile=default,
        openai_api_base=os.environ.get("OPENAI_API_BASE", "http://localhost:8001/v1"),
    )
    assert _identity(settings, monkeypatch, tmp_path) == identity


@pytest.mark.parametrize("switches", [{}, {"enabled": True}, {"enabled": False}])
def test_the_identity_of_a_json_profile_has_no_switch(tmp_path, monkeypatch, switches):
    settings = _json_settings(**switches)
    assert _identity(settings, monkeypatch, tmp_path) == "adf5d605c7e080c7"


def test_the_summary_key_is_not_the_embedding_key_that_the_identity_has(tmp_path, monkeypatch):
    text = _FILE + _SERVER + _OWN_KEY + _SUMMARY
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    used = settings.get_semantic_profiles_config()["local"]["build_metadata"]
    identity = settings.get_semantic_profiles_config(for_identity=True)["local"]["build_metadata"]
    assert used["enrichment_api_key_env"] == "OPENAI_API_KEY"
    assert identity["enrichment_api_key_env"] == "MY_KEY"


def test_vectors_of_a_json_profile_with_a_switch_survive_the_upgrade(complete):
    from mcp_server.utils import semantic_indexer_registry

    ctx = complete
    _switch_off(ctx, enabled=True, summarization={"enabled": True})
    with ctx["monkeypatch"].context() as earlier:  # It hashed the profiles as they are.
        earlier.setattr(semantic_indexer_registry, "profiles_without_switches", dict)
        _build(ctx)
    assert _semantic_state(ctx).ready
    links = _vector_links(ctx)

    _switch_off(ctx)
    assert _semantic_state(ctx).ready  # Only new code would need a summary.
    _switch_off(ctx, enabled=False)
    assert not _semantic_state(ctx).ready
    _switch_off(ctx, enabled=True, summarization={"enabled": True})
    assert _semantic_state(ctx).ready

    _commit(ctx, "delta.py", "def delta():\n    return 4\n")
    ctx["manager"].sync_repository_index(ctx["repo_id"])
    assert _semantic_state(ctx).ready and _vector_links(ctx) > links
    assert len(ctx["summarizer"].requested) == 1


def test_an_open_index_answers_no_query_after_the_profile_is_switched_off(complete):
    ctx = complete
    built, provider = _semantic_force_full(ctx)
    assert built.action == "full_index", built.error
    dispatcher, repo_id = ctx["manager"].dispatcher, ctx["repo_id"]
    registry = dispatcher._semantic_registry
    published = ctx["manager"]._resolve_ctx(repo_id)

    def search():
        return list(dispatcher.graph_search(published, "alpha", semantic=True))

    calls = len(provider.calls)
    assert search() and len(provider.calls) > calls  # The index is open now.
    calls = len(provider.calls)
    _switch_off(ctx, enabled=False)
    with pytest.raises(SemanticSearchFailure) as failed:
        search()
    assert "'fixture' is switched off" in str(failed.value.__cause__)
    with pytest.raises(RuntimeError, match="'fixture' is switched off"):
        with registry.lease(repo_id, ctx=published):
            pass
    with pytest.raises(RuntimeError, match="'fixture' is switched off"):
        registry.get(repo_id)
    assert len(provider.calls) == calls
    assert list(dispatcher.graph_search(published, "alpha", semantic=False))
    _switch_off(ctx, enabled=True)
    assert search() and len(provider.calls) > calls


async def _refused(settings, session, tmp_path) -> str:
    """Prove that no code goes to any summary model and return the reason."""
    writer = LazyChunkWriter(
        str(tmp_path / "index.db"), None, session, summarization_config=_config(settings)
    )
    assert not writer.can_summarize()
    batch = FileBatchSummarizer(
        str(tmp_path / "index.db"), None, session=session, summarization_config=_config(settings)
    )
    store, file_id = _seed_chunk_summary_tables(tmp_path / "index.db", tmp_path)
    store.close()
    chunk = {"chunk_id": "c", "content": "SOURCE", "line_start": 1, "line_end": 1}
    result = await batch.summarize_file_chunks(file_id, "a.py", "SOURCE", [chunk], persist=False)
    assert result.summaries == () and await batch._call_direct_api("s", "SOURCE") == (None, None)
    return writer.refusal()


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_address_variable_counts_as_unset(monkeypatch, value):
    monkeypatch.setenv("MCP_PROFILES_PATH", str(_BUNDLED))
    for name in (
        "SEMANTIC_EMBEDDING_BASE_URL",
        "SEMANTIC_ENRICHMENT_BASE_URL",
        "VLLM_EMBEDDING_BASE_URL",
        "VLLM_SUMMARIZATION_BASE_URL",
    ):
        monkeypatch.setenv(name, value)
    settings = Settings()
    metadata = settings.get_semantic_profiles_config()["oss_high"]["build_metadata"]
    summaries = settings.get_profile_summarization_config("oss_high")
    assert metadata["openai_api_base"] == "http://ai:8001/v1"
    assert metadata["enrichment_api_base"] == summaries["base_url"] == "http://ai:8002/v1"


@pytest.mark.parametrize("address", ['"${MY_SUM}"', '""', "", '"${MY_SUM:}"'])
async def test_a_blank_summary_address_in_a_file_is_refused(
    tmp_path, monkeypatch, no_model, address
):
    text = _YAML.format(switch="").replace(
        "base_url: http://127.0.0.1:9/v1", f"base_url: {address}"
    )
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    assert "Set summarization.base_url" in await _refused(settings, no_model, tmp_path)
    monkeypatch.setattr(
        semantic_preflight,
        "_http_request_json",
        lambda url, **kwargs: {"data": [{"embedding": [0.0, 0.0]}]},
    )
    report = run_semantic_preflight(settings)
    assert report.enrichment.status is ServiceStatus.MISCONFIGURED
    assert "Set summarization.base_url" in report.enrichment.message
    # A variable that names the address is enough.
    monkeypatch.setenv("SEMANTIC_ENRICHMENT_BASE_URL", "http://127.0.0.1:9/other")
    assert _config(settings)["base_url"] == "http://127.0.0.1:9/other"
    assert ComprehensiveChunkWriter(
        "unused.db", None, summarization_config=_config(settings)
    ).can_summarize()


@pytest.mark.parametrize(
    "address, section, said",
    [
        ({"enrichment_api_base": ""}, {}, "Set build_metadata.enrichment_api_base"),
        ({}, {"base_url": ""}, "Set build_metadata.enrichment_api_base"),
        ({}, {"base_url": "http://127.0.0.1:9/own", "api_key_env": "KS"}, "Move the address"),
        (
            {"enrichment_api_base": "http://127.0.0.1:9/v1"},
            {"base_url": "http://127.0.0.1:9/own"},
            "Move the address",
        ),
    ],
)
async def test_a_summary_address_in_json_is_used_or_refused(
    tmp_path, no_model, address, section, said
):
    profiles = json.loads(_json_profile(summarization=section))
    metadata = profiles["local"]["build_metadata"]
    del metadata["enrichment_api_base"]
    metadata.update(address)
    settings = _json_settings()
    settings.semantic_profiles_json = json.dumps(profiles)
    assert said in await _refused(settings, no_model, tmp_path)
    # Switched off stays the reason if the profile is.
    profiles["local"]["enabled"] = False
    settings.semantic_profiles_json = json.dumps(profiles)
    assert "switched off" in _config(settings)["profile_off"]


def test_one_summary_address_may_stand_in_both_places_of_a_json_profile():
    settings = _json_settings(summarization={"base_url": "http://127.0.0.1:9/v1"})
    assert _config(settings).get("enabled") is None


@pytest.mark.parametrize("place", ["summaries", "profile"])
def test_an_empty_variable_switches_nothing_on(tmp_path, monkeypatch, place):
    monkeypatch.setenv("SWITCH", "")
    switch = 'enabled: "${SWITCH:true}"'
    text = _YAML.format(switch=switch if place == "summaries" else "")
    text += f"    {switch}\n" if place == "profile" else ""
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    assert _config(settings)["enabled"] is False


@pytest.mark.parametrize("address", ['"${MY_EMBED}"', '""'])
def test_a_blank_embedding_address_is_refused(tmp_path, monkeypatch, address):
    from mcp_server.config.settings import ModelEndpointRefused, embedding_endpoint

    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:9/fallback")
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    text = _YAML.format(switch="").replace('"http://127.0.0.1:9/embed"', address)
    in_file = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    asked = []
    monkeypatch.setattr(
        semantic_preflight, "_http_request_json", lambda url, **kwargs: asked.append(url) or {}
    )
    for settings, field in (
        (in_file, "serving.vllm.base_url"),
        (_pairs(openai_api_base=""), "blank embedding address"),
    ):
        metadata = settings.get_semantic_profiles_config()["local"]["build_metadata"]
        with pytest.raises(ModelEndpointRefused, match=field):
            embedding_endpoint(metadata)
        assert field in run_semantic_preflight(settings).embedding.message
    assert not [url for url in asked if "embeddings" in url]


def test_an_empty_default_profile_counts_as_unset(monkeypatch):
    monkeypatch.setenv("MCP_PROFILES_PATH", str(_BUNDLED))
    monkeypatch.setenv("SEMANTIC_DEFAULT_PROFILE", " ")
    assert Settings.from_environment().get_semantic_default_profile() == "oss_high"
    for value, profile in (("", "oss_high"), ("legacy-default", "commercial_high")):
        settings = Settings(semantic_default_profile=value)
        assert settings.get_semantic_default_profile() == profile


@pytest.mark.parametrize("provider", ["", "    provider:\n"])
@pytest.mark.parametrize("backend", ["vllm", "ollama"])
async def test_a_server_without_a_provider_is_refused(
    tmp_path, monkeypatch, no_model, backend, provider
):
    text = _YAML.format(switch="").replace("vllm:", f"{backend}:")
    text = text.replace("    provider: openai_compatible\n", provider)
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    monkeypatch.setenv("VOYAGE_API_KEY", "synthetic-voyage")
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    said = rf"'local' names a server \(serving.{backend}.base_url\) but no provider"
    profiles = settings.get_semantic_profiles_config()
    with pytest.raises(ValueError, match=said):
        SemanticProfileRegistry.from_raw(profiles, "local")
    monkeypatch.setattr(
        semantic_preflight, "_http_request_json", lambda url, **kwargs: {"result": {}}
    )
    assert "but no provider" in run_semantic_preflight(settings).profiles.message
    assert "but no provider" in await _refused(settings, no_model, tmp_path)


def test_a_profile_without_provider_and_server_stays_voyage(tmp_path, monkeypatch):
    text = "profiles:\n  local:\n    model: {name: voyage-code-3, output_dimension: 2}\n"
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=text)
    registry = SemanticProfileRegistry.from_raw(settings.get_semantic_profiles_config(), "local")
    assert registry.get().provider == "voyage"
    blank = text + "    provider:\n"
    settings = _yaml_settings(tmp_path, monkeypatch, "", text=blank)
    with pytest.raises(ValueError, match="'local' has a blank provider"):
        SemanticProfileRegistry.from_raw(settings.get_semantic_profiles_config(), "local")


@pytest.mark.parametrize("key", [None, "OPENAI_API_KEY", "KB"])
@pytest.mark.parametrize(
    "variables, address",
    [
        ({}, "http://localhost:8001/v1"),
        ({"OPENAI_API_BASE": "", "OPENAI_BASE_URL": ""}, "http://localhost:8001/v1"),
        ({"OPENAI_BASE_URL": "http://127.0.0.1:9/general"}, "http://127.0.0.1:9/general"),
        (
            {
                "OPENAI_API_BASE": "http://127.0.0.1:9/old",
                "OPENAI_BASE_URL": "http://127.0.0.1:9/g",
            },
            "http://127.0.0.1:9/old",
        ),
        (
            {
                "OPENAI_API_BASE": "http://localhost:8001/v1",
                "OPENAI_BASE_URL": "http://127.0.0.1:9/g",
            },
            "http://localhost:8001/v1",
        ),
    ],
)
def test_preflight_and_build_ask_one_server_for_a_key_without_an_address(
    monkeypatch, variables, address, key
):
    from mcp_server.config.settings import ModelEndpointRefused, embedding_endpoint
    from mcp_server.utils.embedding_providers import create_embedding_provider

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    monkeypatch.setenv("KB", "synthetic-b")
    monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:6333")
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    profiles = _pairs(**({"embedding_api_key_env": key} if key else {})).semantic_profiles_json
    monkeypatch.setenv("SEMANTIC_PROFILES_JSON", profiles)
    monkeypatch.setenv("SEMANTIC_DEFAULT_PROFILE", "local")
    settings = Settings.from_environment()
    settings.semantic_search_enabled = True
    sent = []

    def answer(url, headers=None, **kwargs):
        if ":6333" not in url:
            sent.append((url.removesuffix("/embeddings"), headers["Authorization"]))
        return {"data": [{"embedding": [0.0, 0.0]}]}

    monkeypatch.setattr(semantic_preflight, "_http_request_json", answer)
    report = run_semantic_preflight(settings)
    metadata = settings.get_semantic_profiles_config()["local"]["build_metadata"]
    base_url, key_env = embedding_endpoint(metadata)

    def client():
        return create_embedding_provider(
            "openai_compatible",
            "embedder",
            2,
            api_key=os.environ.get(key_env) if key_env else None,
            base_url=base_url,
            api_key_env=key_env,
        ).client

    if key == "KB" and address.endswith("/general"):
        assert sent == [] and "only OPENAI_BASE_URL names" in report.embedding.message
        with pytest.raises(ModelEndpointRefused, match="only OPENAI_BASE_URL names"):
            client()
        return
    expected = "synthetic-b" if key == "KB" else "synthetic-openai"
    assert sent == [(address, f"Bearer {expected}")]
    built = client()
    assert (str(built.base_url).rstrip("/"), built.api_key) == (address, expected)


def test_setup_checks_the_address_given_to_it(monkeypatch):
    from mcp_server.config.settings import fallback_embedding_address

    monkeypatch.setenv("OPENAI_API_BASE", "http://127.0.0.1:9/old")
    for chosen in ("http://127.0.0.1:9/chosen", "http://localhost:8001/v1"):
        assert fallback_embedding_address("KB", chosen) == chosen


@pytest.mark.parametrize("place", ["other profile", "summaries", "profile in use"])
def test_vectors_built_while_a_false_switch_was_ignored_survive_the_upgrade(complete, place):
    from mcp_server.utils import semantic_indexer_registry

    ctx = complete
    profiles = json.loads(ctx["fixture_profiles"])
    written = json.loads(ctx["fixture_profiles"])
    if place == "other profile":
        profiles["other"] = {**profiles["fixture"], "enabled": True}
        written["other"] = {**profiles["fixture"], "enabled": False}
    elif place == "summaries":
        written["fixture"]["summarization"] = {"enabled": False}
    else:
        written["fixture"]["enabled"] = False
    ctx["settings"].semantic_profiles_json = json.dumps(profiles)
    with ctx["monkeypatch"].context() as earlier:  # It hashed the profiles as they are.
        earlier.setattr(semantic_indexer_registry, "profiles_without_switches", lambda _: written)
        _build(ctx)
    ctx["settings"].semantic_profiles_json = json.dumps(written)
    info = ctx["registry"].get_repository(ctx["repo_id"])
    root = semantic_indexer_registry.SemanticIndexerRegistry.generation_root(info)
    assert root.is_dir()
    assert _semantic_state(ctx).ready is (place != "profile in use")
    if place == "profile in use":
        published = ctx["manager"]._resolve_ctx(ctx["repo_id"])
        with pytest.raises(RuntimeError, match="'fixture' is switched off"):
            with ctx["manager"].dispatcher._semantic_registry.lease(ctx["repo_id"], ctx=published):
                pass


@pytest.mark.parametrize("empty", [None, [], {}])
async def test_an_empty_json_profile_is_refused(tmp_path, no_model, empty):
    settings = _json_settings()
    settings.semantic_profiles_json = json.dumps({"local": empty})
    assert "'local' is not defined or empty" in await _refused(settings, no_model, tmp_path)


def test_the_refusal_of_a_json_summary_address_names_the_field_of_its_key():
    settings = _json_settings(
        summarization={"base_url": "http://127.0.0.1:9/own", "api_key_env": "KS"}
    )
    assert "build_metadata.enrichment_api_key_env" in _config(settings)["profile_off"]


def test_the_refusal_of_a_server_without_a_provider_names_the_address_in_use(tmp_path, monkeypatch):
    text = _YAML.format(switch="").replace("    provider: openai_compatible\n", "")
    ollama = text.replace("vllm:", "ollama:")
    both = text.replace("serving: {", 'serving: {ollama: {base_url: "http://127.0.0.1:9/o"}, ')
    for written, field in ((ollama, "ollama"), (text, "vllm"), (both, "vllm")):
        settings = _yaml_settings(tmp_path, monkeypatch, "", text=written)
        said = _config(settings)["profile_off"]
        assert f"names a server (serving.{field}.base_url)" in said
        assert ("Only serving.vllm.base_url is used" in said) is (field == "ollama")
