"""Offline checks for the semantic canary's secret handling and receipt (#113)."""

from __future__ import annotations

import json
import subprocess

import pytest

from scripts import semantic_canary as canary


def _args(**overrides):
    argv = [
        "--qdrant-url",
        "http://127.0.0.1:9",
        "--embedder-url",
        "http://127.0.0.1:9/v1",
        "--model",
        "synthetic-model",
    ]
    for key, value in overrides.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    return canary.parse_args(argv)


def test_server_env_is_minimal_and_carries_secrets_by_name(tmp_path, monkeypatch):
    monkeypatch.setenv("CANARY_LEAK_SENTINEL", "operator-value")
    monkeypatch.setenv("OPENAI_API_KEY", "operator-openai-key")
    profile = canary.build_profile(
        model="m",
        dimension=8,
        embedder_url="http://embed/v1",
        enrichment_url="http://enrich/v1",
        enrichment_model="chat",
        key_env="CANARY_EMBEDDER_API_KEY",
    )
    env = canary.server_env(
        tmp_path,
        qdrant_url="http://qdrant",
        qdrant_key="q-secret",
        profile_id="canary-test",
        profile=profile,
        key_env="CANARY_EMBEDDER_API_KEY",
        embedder_key="e-secret",
    )
    assert "CANARY_LEAK_SENTINEL" not in env
    assert "OPENAI_API_KEY" not in env
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    assert env["SEMANTIC_AUTOSTART_QDRANT"] == "false"
    assert env["QDRANT_API_KEY"] == "q-secret"
    assert env["CANARY_EMBEDDER_API_KEY"] == "e-secret"
    profiles = json.loads(env["SEMANTIC_PROFILES_JSON"])
    assert env["SEMANTIC_DEFAULT_PROFILE"] == "canary-test"
    assert profiles["canary-test"]["build_metadata"]["embedding_api_key_env"] == (
        "CANARY_EMBEDDER_API_KEY"
    )
    # The profile names the key's variable, never the key itself.
    assert "e-secret" not in env["SEMANTIC_PROFILES_JSON"]
    assert "q-secret" not in env["SEMANTIC_PROFILES_JSON"]


def test_profile_without_key_env_names_no_key():
    profile = canary.build_profile(
        model="m",
        dimension=8,
        embedder_url="http://embed/v1",
        enrichment_url="http://embed/v1",
        enrichment_model="chat",
        key_env=None,
    )
    assert not any(key.endswith("_key_env") for key in profile["build_metadata"])


def _base_profile(root, base="oss_high", dimension=4096):
    return canary.write_base_profile(
        root,
        base,
        "canary-abc",
        model="Qwen/Qwen3-Embedding-8B",
        dimension=dimension,
        embedder_url="http://127.0.0.1:9/embed/v1",
        enrichment_url="http://127.0.0.1:9/enrich/v1",
        enrichment_model="chat",
        key_env="CANARY_EMBEDDER_API_KEY",
    )


def test_base_profile_keeps_the_shipped_limits_under_the_run_id(tmp_path, monkeypatch):
    from mcp_server.config.settings import Settings

    env = canary.server_env(
        tmp_path,
        qdrant_url="http://qdrant",
        qdrant_key="q-secret",
        profile_id="canary-abc",
        profile=_base_profile(tmp_path),
        key_env="CANARY_EMBEDDER_API_KEY",
        embedder_key=None,
    )
    assert "SEMANTIC_PROFILES_JSON" not in env
    for name in list(canary.os.environ):
        if name.startswith(("SEMANTIC_", "VLLM_", "MCP_PROFILES")):
            monkeypatch.delenv(name)
    for name in ("MCP_PROFILES_PATH", "SEMANTIC_DEFAULT_PROFILE"):
        monkeypatch.setenv(name, env[name])
    settings = Settings.from_environment()
    assert settings.get_semantic_default_profile() == "canary-abc"
    profile = settings.get_semantic_profiles_config()["canary-abc"]
    summaries = settings.get_profile_summarization_config("canary-abc")
    assert (profile["distance_metric"], profile["normalization_policy"]) == ("dot", "l2")
    assert profile["vector_dimension"] == 4096
    assert profile["build_metadata"]["embedding_api_base"] == "http://127.0.0.1:9/embed/v1"
    assert "oss_high" not in profile["build_metadata"]["collection_name"]
    assert summaries["base_url"] == "http://127.0.0.1:9/enrich/v1"
    assert summaries["timeout_s"] == 60
    assert summaries["api_key_env"] == "CANARY_EMBEDDER_API_KEY"
    # One summary call must fit into the stage, and the stage into the tool call.
    assert 3 * summaries["timeout_s"] < float(env["SEMANTIC_STAGE_TIMEOUT_SECONDS"])
    assert float(env["SEMANTIC_STAGE_TIMEOUT_SECONDS"]) < _args().tool_timeout


def test_base_profile_refuses_commercial_unknown_and_mismatched(tmp_path):
    for base in ("commercial_high", "no_such_profile"):
        with pytest.raises(canary.CanaryFailure, match="base_profile_not_self_hosted"):
            _base_profile(tmp_path, base)
    with pytest.raises(canary.CanaryFailure, match="base_profile_model_mismatch"):
        _base_profile(tmp_path, dimension=8)


def test_entrypoint_prefers_the_running_install_and_can_register(tmp_path, monkeypatch):
    monkeypatch.setattr(canary.shutil, "which", lambda _name: "/other/bin/index-it-mcp")
    monkeypatch.setattr(canary.sys, "executable", str(tmp_path / "python"))
    assert canary.entrypoint_argv("/given") == ["/given"]
    assert canary.entrypoint_argv(None) == ["/other/bin/index-it-mcp"]
    (tmp_path / "index-it-mcp").touch()
    assert canary.entrypoint_argv(None) == [str(tmp_path / "index-it-mcp")]


def test_entrypoint_fallback_has_the_commands_the_canary_runs(tmp_path, monkeypatch):
    real = canary.sys.executable
    monkeypatch.setattr(canary.shutil, "which", lambda _name: None)
    monkeypatch.setattr(canary.sys, "executable", str(tmp_path / "python"))
    argv = canary.entrypoint_argv(None)
    assert argv[0] == str(tmp_path / "python")
    for command in (["repository", "register"], ["stdio"]):
        done = subprocess.run(
            [real, *argv[1:], *command, "--help"], capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, done.stderr


def test_missing_qdrant_key_fails_closed_without_secrets(monkeypatch):
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    receipt = canary.run_canary(_args())
    assert receipt["result"] == "fail"
    assert receipt["failed_check"] == "qdrant_api_key_missing"
    assert set(receipt) <= canary.RECEIPT_KEYS


def test_receipt_rejects_unexpected_keys(tmp_path):
    with pytest.raises(ValueError):
        canary.write_receipt(tmp_path / "r.json", {"schema": "x", "env": {}})
    path = tmp_path / "nested" / "r.json"
    canary.write_receipt(path, {"schema": canary.RECEIPT_SCHEMA, "result": "fail"})
    assert json.loads(path.read_text())["result"] == "fail"


def test_anonymous_checks_require_every_status_to_be_401():
    canary.require_anonymous_denied([401, 401], "x")
    for statuses in ([], [401, 200], [0]):
        with pytest.raises(canary.CanaryFailure):
            canary.require_anonymous_denied(statuses, "x")


def test_search_check_requires_top_hit_and_linkage():
    good = {
        "results": [
            {
                "file": "/r/balance.py",
                "semantic_source": "semantic",
                "semantic_profile_id": "canary-a",
                "semantic_collection_name": "ci__x__canary-a__g",
            }
        ],
        "semantic_source": "semantic",
        "semantic_profile_id": "canary-a",
        "semantic_collection_name": "ci__x__canary-a__g",
    }
    assert canary.check_search(good, "balance.py", "canary-a") == "ci__x__canary-a__g"
    with pytest.raises(canary.CanaryFailure, match="semantic_top_hit_mismatch"):
        canary.check_search(good, "catalog.py", "canary-a")
    with pytest.raises(canary.CanaryFailure, match="semantic_linkage_mismatch"):
        canary.check_search(good, "balance.py", "other")
    with pytest.raises(canary.CanaryFailure, match="semantic_query_refused"):
        canary.check_search({"code": "semantic_not_ready", "results": []}, "balance.py", "a")


def test_failure_code_unwraps_task_groups():
    nested = ExceptionGroup("outer", [ExceptionGroup("inner", [canary.CanaryFailure("x_code")])])
    assert canary.failure_code(nested) == "x_code"
    assert canary.failure_code(ExceptionGroup("g", [TimeoutError()])) == "timeout"
    assert canary.failure_code(ValueError("secret text")) == "unexpected_ValueError"


def test_queries_share_no_lexical_term_with_any_fixture_file():
    texts = [*canary.CORPUS, *canary.CORPUS.values()]
    for query, expected in canary.QUERIES:
        assert expected in canary.CORPUS
        assert canary.overlap_terms(query, texts) == set(), query
    # The helper does catch overlap (the old, lexically matching queries).
    assert canary.overlap_terms("find a product by its code", texts) == {
        "find",
        "product",
        "code",
        "its",
    }


def test_owned_collections_are_new_and_in_the_exact_namespace():
    prefix = canary.namespace_prefix("repo-a", "canary-" + "a" * 32)
    other_repo = canary.namespace_prefix("repo-b", "canary-" + "a" * 32)
    assert prefix.startswith("ci__") and prefix.endswith("__canary-" + "a" * 32 + "__")
    before = {prefix + "old", "unrelated"}
    after = before | {prefix + "gen1", other_repo + "gen1", "ci__x__canary-b__gen", "new-other"}
    assert canary.owned_collections(before, after, prefix) == [prefix + "gen1"]
    assert canary.RUN_ID_BYTES >= 16


def test_anonymous_verdict():
    assert canary.anonymous_verdict([401, 401], 401) is None
    assert canary.anonymous_verdict(None, 401) is None
    assert canary.anonymous_verdict([401, 200], 401) == "anonymous_access_during"
    assert canary.anonymous_verdict([], 401) == "anonymous_access_during"
    assert canary.anonymous_verdict([401], 0) == "anonymous_access_after"
    assert canary.anonymous_verdict(None, 200) == "anonymous_access_after"


@pytest.fixture
def fake_flow(monkeypatch):
    """Stub every external step so run_canary's bookkeeping can be checked offline."""
    state = {"anon": [], "session": None, "rmtree_fails": False, "deleted": []}
    monkeypatch.setenv("QDRANT_API_KEY", "q-secret")

    def anonymous_status(_url):
        return state["anon"].pop(0) if len(state["anon"]) > 1 else state["anon"][0]

    async def run_session(*_args, **_kwargs):
        if isinstance(state["session"], Exception):
            raise state["session"]
        return state["session"]

    real_rmtree = canary.shutil.rmtree

    def rmtree(path, *args, **kwargs):
        real_rmtree(path, ignore_errors=True)
        if state["rmtree_fails"]:
            raise OSError("synthetic")

    monkeypatch.setattr(canary, "anonymous_status", anonymous_status)
    monkeypatch.setattr(canary, "ANONYMOUS_PROBE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(canary, "http_json", lambda *a, **k: (200, None))
    monkeypatch.setattr(canary, "probe_dimension", lambda *a: 8)
    monkeypatch.setattr(canary, "create_repository", lambda root: root / "repo")
    monkeypatch.setattr(canary, "server_env", lambda *a, **k: {})
    monkeypatch.setattr(canary, "run_quiet", lambda *a, **k: None)
    monkeypatch.setattr(canary, "read_repository_id", lambda root: "repo-id")
    monkeypatch.setattr(canary, "list_collections", lambda *a: set())
    monkeypatch.setattr(canary, "run_session", run_session)
    monkeypatch.setattr(canary, "collection_shape", lambda *a: (8, 3))
    monkeypatch.setattr(canary, "require_file_vectors", lambda *a: None)
    monkeypatch.setattr(
        canary,
        "delete_owned_collections",
        lambda url, key, before, prefix: state["deleted"].append(prefix) or True,
    )
    monkeypatch.setattr(canary.shutil, "rmtree", rmtree)
    state["prefix"] = lambda profile: canary.namespace_prefix("repo-id", profile)
    return state


def _session_collection(monkeypatch, state):
    """Make the fake session return a collection in the run's own namespace."""
    real = canary.namespace_prefix

    def capture(repo_id, profile_id):
        prefix = real(repo_id, profile_id)
        if state["session"] is None:
            state["session"] = prefix + "gen"
        return prefix

    monkeypatch.setattr(canary, "namespace_prefix", capture)


def test_fake_flow_passes_and_cleans_up(fake_flow, monkeypatch):
    fake_flow["anon"] = [401]
    _session_collection(monkeypatch, fake_flow)
    receipt = canary.run_canary(_args())
    assert receipt["result"] == "pass", receipt["failed_check"]
    assert len(fake_flow["deleted"]) == 1


def test_anonymous_failure_during_a_failed_session_outranks_it(fake_flow):
    fake_flow["anon"] = [401, 200]
    fake_flow["session"] = canary.CanaryFailure("semantic_top_hit_mismatch")
    receipt = canary.run_canary(_args())
    assert receipt["result"] == "fail"
    assert receipt["failed_check"] == "anonymous_access_during"
    assert len(fake_flow["deleted"]) == 1  # cleanup still ran


def test_anonymous_failure_after_an_earlier_failure_outranks_it(fake_flow, monkeypatch):
    fake_flow["anon"] = [401, 0]

    def fail(*_args):
        raise canary.CanaryFailure("embedder_dimension_probe_failed")

    monkeypatch.setattr(canary, "probe_dimension", fail)
    receipt = canary.run_canary(_args())
    assert receipt["failed_check"] == "anonymous_access_after"
    assert fake_flow["deleted"] == []  # nothing was created, nothing is deleted


def test_temporary_cleanup_failure_fails_a_passing_run(fake_flow, monkeypatch):
    fake_flow["anon"] = [401]
    fake_flow["rmtree_fails"] = True
    _session_collection(monkeypatch, fake_flow)
    receipt = canary.run_canary(_args())
    assert receipt["result"] == "fail"
    assert receipt["failed_check"] == "temporary_cleanup_failed"


def test_failure_log_is_kept_only_for_a_failed_run(fake_flow, monkeypatch, tmp_path):
    async def failing_session(_argv, _env, root, *_args, **_kwargs):
        (root / "server.log").write_text("synthetic server log")
        raise canary.CanaryFailure("semantic_not_ready")

    fake_flow["anon"] = [401]
    monkeypatch.setattr(canary, "run_session", failing_session)
    log = tmp_path / "private" / "server.log"
    receipt = canary.run_canary(_args(failure_log=log))
    assert receipt["failed_check"] == "semantic_not_ready"
    assert log.read_text() == "synthetic server log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert "failure_log" not in receipt

    # An existing file is never overwritten, and the run still reports its own code.
    receipt = canary.run_canary(_args(failure_log=log))
    assert receipt["failed_check"] == "semantic_not_ready"
    assert log.read_text() == "synthetic server log"


def test_passing_run_keeps_no_log(fake_flow, monkeypatch, tmp_path):
    fake_flow["anon"] = [401]
    _session_collection(monkeypatch, fake_flow)
    log = tmp_path / "server.log"
    assert canary.run_canary(_args(failure_log=log))["result"] == "pass"
    assert not log.exists()
