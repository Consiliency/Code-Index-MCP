"""Tests for INFERPROFILES deployment-profile contract (IF-0-INFERPROFILES-1).

These tests are network-free: no provider or reranker is ever constructed. The
profile registry is declarative (provider *name strings* + a reranker-path
enum), so wiring assertions read the declared identifiers rather than building
``VoyageEmbeddingProvider`` (which imports voyageai and demands an API key).

The load-bearing test is ``test_fleet_provider_down_degrades_without_collection_mutation``:
it drives the COMMITTED, fail-closed ``ensure_qdrant_collection`` (INFERSAFE /
EMBEDPROV no-mutation) with a spy client under a shape mismatch and asserts a
``blocked`` result with zero destructive collection calls, alongside a clean
degraded diagnostic from the profile degradation policy.
"""

import re
import subprocess
from pathlib import Path

import pytest

from mcp_server.config.settings import (
    DEFAULT_DEPLOYMENT_PROFILE,
    DEPLOYMENT_PROFILES,
    CommercialEgressNotOptedIn,
    DegradationDiagnostic,
    DeploymentProfile,
    DeploymentProfileContract,
    RerankerPath,
    apply_degradation_policy,
    commercial_egress_allowed,
    deployment_profile_is_explicitly_set,
    learned_models_allowed,
    resolve_active_deployment_profile,
    resolve_deployment_profile,
)

# ---------------------------------------------------------------------------
# Per-profile wiring
# ---------------------------------------------------------------------------


def test_all_four_profiles_registered():
    assert set(DEPLOYMENT_PROFILES) == {
        DeploymentProfile.STANDALONE_LOCAL,
        DeploymentProfile.FLEET_LOCAL,
        DeploymentProfile.COMMERCIAL,
        DeploymentProfile.LEXICAL_ONLY,
    }
    for profile, contract in DEPLOYMENT_PROFILES.items():
        assert contract.profile is profile
        assert isinstance(contract, DeploymentProfileContract)
        assert contract.egress_disclosure  # always present


def test_standalone_local_wiring():
    contract = resolve_deployment_profile(DeploymentProfile.STANDALONE_LOCAL)
    assert contract.embedding_provider == "openai_compatible"
    assert contract.embedding_provider_locality == "local"
    assert contract.reranker_path is RerankerPath.STANDALONE_IN_PROCESS
    assert contract.requires_learned_models is True
    assert contract.commercial_egress is False
    assert contract.fallback_profile is DeploymentProfile.LEXICAL_ONLY


def test_fleet_local_wiring():
    contract = resolve_deployment_profile("fleet_local")
    assert contract.embedding_provider == "openai_compatible"
    assert contract.embedding_provider_locality == "private_endpoint"
    assert contract.reranker_path is RerankerPath.ENDPOINT
    assert contract.requires_learned_models is True
    assert contract.commercial_egress is False
    assert contract.fallback_profile is DeploymentProfile.LEXICAL_ONLY


def test_commercial_wiring():
    contract = resolve_deployment_profile("commercial", allow_commercial=True)
    assert contract.embedding_provider == "voyage"
    assert contract.embedding_provider_locality == "commercial"
    assert contract.reranker_path is RerankerPath.COMMERCIAL_ENDPOINT
    assert contract.requires_learned_models is True
    assert contract.commercial_egress is True
    assert contract.fallback_profile is DeploymentProfile.LEXICAL_ONLY


def test_lexical_only_wiring():
    contract = resolve_deployment_profile(DeploymentProfile.LEXICAL_ONLY)
    assert contract.embedding_provider is None
    assert contract.embedding_provider_locality == "none"
    assert contract.reranker_path is RerankerPath.NONE
    assert contract.commercial_egress is False


# ---------------------------------------------------------------------------
# lexical_only has NO learned-model dependency
# ---------------------------------------------------------------------------


def test_lexical_only_has_no_learned_model_dependency():
    contract = resolve_deployment_profile(DeploymentProfile.LEXICAL_ONLY)
    assert contract.requires_learned_models is False
    assert contract.is_lexical_only is True
    assert contract.embedding_provider is None
    assert contract.reranker_path is RerankerPath.NONE
    # It is the only profile with no learned-model dependency.
    learned = {p for p, c in DEPLOYMENT_PROFILES.items() if not c.requires_learned_models}
    assert learned == {DeploymentProfile.LEXICAL_ONLY}


def test_lexical_only_is_the_safe_default():
    assert DEFAULT_DEPLOYMENT_PROFILE is DeploymentProfile.LEXICAL_ONLY
    # Resolving with no arguments must yield a non-egress, no-learned-model path.
    contract = resolve_deployment_profile()
    assert contract.commercial_egress is False
    assert contract.requires_learned_models is False


# ---------------------------------------------------------------------------
# commercial is opt-in + egress-flagged, never implicit
# ---------------------------------------------------------------------------


def test_commercial_requires_explicit_opt_in():
    with pytest.raises(CommercialEgressNotOptedIn):
        resolve_deployment_profile(DeploymentProfile.COMMERCIAL)
    with pytest.raises(CommercialEgressNotOptedIn):
        resolve_deployment_profile("commercial", allow_commercial=False)


def test_commercial_is_flagged_as_source_code_egress():
    contract = resolve_deployment_profile("commercial", allow_commercial=True)
    assert contract.commercial_egress is True
    assert "EGRESS" in contract.egress_disclosure.upper()
    assert "source code" in contract.egress_disclosure.lower()


def test_commercial_is_the_only_egress_profile():
    egress = {p for p, c in DEPLOYMENT_PROFILES.items() if c.commercial_egress}
    assert egress == {DeploymentProfile.COMMERCIAL}


def test_default_resolution_is_never_commercial():
    # No profile resolves to commercial without the explicit opt-in flag.
    for profile in DeploymentProfile:
        if profile is DeploymentProfile.COMMERCIAL:
            continue
        contract = resolve_deployment_profile(profile)
        assert contract.commercial_egress is False


def test_unknown_profile_raises():
    with pytest.raises(ValueError):
        resolve_deployment_profile("nonexistent_profile")


# ---------------------------------------------------------------------------
# Active-profile resolver (env-driven entry point for consuming lanes)
# ---------------------------------------------------------------------------


def test_active_profile_defaults_to_lexical_only():
    # Empty env -> the safe, dependency-free, no-egress default.
    contract = resolve_active_deployment_profile(env={})
    assert contract.profile is DeploymentProfile.LEXICAL_ONLY
    assert contract.commercial_egress is False
    assert contract.requires_learned_models is False


def test_active_profile_reads_named_profile():
    contract = resolve_active_deployment_profile(env={"MCP_DEPLOYMENT_PROFILE": "fleet_local"})
    assert contract.profile is DeploymentProfile.FLEET_LOCAL
    assert contract.embedding_provider == "openai_compatible"
    assert contract.commercial_egress is False


def test_active_profile_commercial_without_optin_raises():
    with pytest.raises(CommercialEgressNotOptedIn):
        resolve_active_deployment_profile(env={"MCP_DEPLOYMENT_PROFILE": "commercial"})
    # An explicitly falsey opt-in is still a refusal.
    with pytest.raises(CommercialEgressNotOptedIn):
        resolve_active_deployment_profile(
            env={"MCP_DEPLOYMENT_PROFILE": "commercial", "MCP_ALLOW_COMMERCIAL_EGRESS": "0"}
        )


def test_active_profile_commercial_with_optin_resolves():
    contract = resolve_active_deployment_profile(
        env={"MCP_DEPLOYMENT_PROFILE": "commercial", "MCP_ALLOW_COMMERCIAL_EGRESS": "1"}
    )
    assert contract.profile is DeploymentProfile.COMMERCIAL
    assert contract.commercial_egress is True
    assert contract.embedding_provider == "voyage"


def test_active_profile_unknown_name_raises():
    with pytest.raises(ValueError):
        resolve_active_deployment_profile(env={"MCP_DEPLOYMENT_PROFILE": "bogus_profile"})


# ---------------------------------------------------------------------------
# Degradation policy
# ---------------------------------------------------------------------------


def test_degradation_healthy_probe_keeps_profile():
    contract = resolve_deployment_profile("fleet_local")
    active, diag = apply_degradation_policy(contract, probe=lambda: None)
    assert active.profile is DeploymentProfile.FLEET_LOCAL
    assert diag.degraded is False
    assert diag.collection_mutated is False


def test_no_fallback_ever_escalates_into_commercial():
    for profile, contract in DEPLOYMENT_PROFILES.items():
        if contract.fallback_profile is None:
            continue
        fallback = DEPLOYMENT_PROFILES[contract.fallback_profile]
        assert fallback.commercial_egress is False
        assert fallback.profile is DeploymentProfile.LEXICAL_ONLY


# ---------------------------------------------------------------------------
# Spy Qdrant client for the committed fail-closed collection lifecycle.
# ---------------------------------------------------------------------------


class _FakeVectors:
    def __init__(self, size, distance):
        self.size = size
        self.distance = distance


class _FakeParams:
    def __init__(self, vectors):
        self.vectors = vectors


class _FakeConfig:
    def __init__(self, params):
        self.params = params


class _FakeCollectionInfo:
    def __init__(self, vectors):
        self.config = _FakeConfig(_FakeParams(vectors))


class _FakeCollectionDescription:
    def __init__(self, name):
        self.name = name


class _FakeCollections:
    def __init__(self, names):
        self.collections = [_FakeCollectionDescription(n) for n in names]


class SpyQdrantClient:
    """Records every mutating call so a test can assert zero collection mutation.

    Reports an EXISTING collection whose vector shape mismatches the expected
    dimension, driving the committed ``ensure_qdrant_collection`` down its
    fail-closed ``blocked`` branch (``allow_recreate`` defaults to ``False``).
    """

    def __init__(self, *, existing_name, actual_size, actual_distance):
        self._existing_name = existing_name
        self._actual_size = actual_size
        self._actual_distance = actual_distance
        self.create_calls = []
        self.recreate_calls = []
        self.delete_calls = []

    def get_collections(self):
        return _FakeCollections([self._existing_name])

    def get_collection(self, name):
        return _FakeCollectionInfo(_FakeVectors(self._actual_size, self._actual_distance))

    # Mutating operations — must NOT be called on the fail-closed path.
    def create_collection(self, *args, **kwargs):
        self.create_calls.append((args, kwargs))

    def recreate_collection(self, *args, **kwargs):
        self.recreate_calls.append((args, kwargs))

    def delete_collection(self, *args, **kwargs):
        self.delete_calls.append((args, kwargs))


def test_fleet_provider_down_degrades_without_collection_mutation():
    """Provider-down under a fleet profile: clean degraded diagnostic AND the
    committed collection lifecycle stays fail-closed with zero mutation.

    This composes the INFERPROFILES degradation policy with the committed
    EMBEDPROV no-mutation / INFERSAFE fail-closed ``ensure_qdrant_collection``.
    """
    # Import the COMMITTED lifecycle function; skip honestly if the qdrant dep is
    # unavailable in this env rather than degrading to a tautology.
    semantic_indexer = pytest.importorskip("mcp_server.utils.semantic_indexer")
    from mcp_server.utils.semantic_indexer import SemanticIndexer, ensure_qdrant_collection

    # 1) Degradation policy: fleet provider is down -> degrade to lexical_only.
    contract = resolve_deployment_profile("fleet_local")

    def _provider_down():
        raise ConnectionError("ai-stack embedding endpoint unreachable")

    active, diag = apply_degradation_policy(contract, probe=_provider_down)

    assert diag.degraded is True
    assert diag.requested_profile is DeploymentProfile.FLEET_LOCAL
    assert diag.active_profile is DeploymentProfile.LEXICAL_ONLY
    assert active.profile is DeploymentProfile.LEXICAL_ONLY
    assert active.requires_learned_models is False
    # Diagnostic names the ACTUAL path taken and the failed component.
    assert "fleet_local" in diag.actual_path
    assert "lexical_only" in diag.actual_path
    assert diag.failed_component == "openai_compatible"
    assert "ConnectionError" in (diag.reason or "")
    assert diag.collection_mutated is False

    # 2) Composition with the committed fail-closed collection lifecycle: a live
    # collection with a mismatched shape must yield ``blocked`` and touch nothing.
    expected_distance = SemanticIndexer.resolve_qdrant_distance("cosine")
    spy = SpyQdrantClient(
        existing_name="code-embeddings",
        actual_size=512,  # mismatches expected 1024 below
        actual_distance=expected_distance,
    )

    result = ensure_qdrant_collection(
        spy,
        collection_name="code-embeddings",
        expected_dimension=1024,
        distance_metric="cosine",
        # allow_recreate defaults False (runtime path) — do not pass it.
    )

    assert result.status == "blocked"
    # Zero collection mutation on a provider/shape fault.
    assert spy.recreate_calls == []
    assert spy.create_calls == []
    assert spy.delete_calls == []
    assert diag.collection_mutated is False


def test_degradation_diagnostic_serializes():
    contract = resolve_deployment_profile("standalone_local")
    _, diag = apply_degradation_policy(
        contract, probe=lambda: (_ for _ in ()).throw(RuntimeError("model missing"))
    )
    payload = diag.as_dict()
    assert payload["requested_profile"] == "standalone_local"
    assert payload["active_profile"] == "lexical_only"
    assert payload["degraded"] is True
    assert payload["collection_mutated"] is False
    assert isinstance(diag, DegradationDiagnostic)


# ---------------------------------------------------------------------------
# Backward-compatible enforcement helpers (GF1: unset -> legacy allow)
# ---------------------------------------------------------------------------


def test_profile_explicitly_set_discriminates_unset_from_lexical_only():
    # The discriminator that keeps enforcement backward-compatible: an ABSENT env
    # var (legacy operator) is NOT the same as an explicitly-chosen lexical_only.
    assert deployment_profile_is_explicitly_set(env={}) is False
    assert (
        deployment_profile_is_explicitly_set(env={"MCP_DEPLOYMENT_PROFILE": "lexical_only"}) is True
    )


def test_commercial_egress_allowed_unset_is_legacy_allow():
    # Operator never opted into the profile system -> preserve prior behavior.
    assert commercial_egress_allowed(env={}) is True


def test_commercial_egress_allowed_explicit_noncommercial_forbids():
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "lexical_only"}) is False
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "fleet_local"}) is False
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "standalone_local"}) is False


def test_commercial_egress_allowed_commercial_requires_explicit_optin():
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "commercial"}) is False
    assert (
        commercial_egress_allowed(
            env={"MCP_DEPLOYMENT_PROFILE": "commercial", "MCP_ALLOW_COMMERCIAL_EGRESS": "0"}
        )
        is False
    )
    assert (
        commercial_egress_allowed(
            env={"MCP_DEPLOYMENT_PROFILE": "commercial", "MCP_ALLOW_COMMERCIAL_EGRESS": "1"}
        )
        is True
    )


def test_commercial_egress_allowed_unknown_profile_fails_closed():
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "bogus_profile"}) is False


def test_learned_models_allowed_only_forbidden_under_explicit_lexical_only():
    assert learned_models_allowed(env={}) is True  # legacy
    assert learned_models_allowed(env={"MCP_DEPLOYMENT_PROFILE": "fleet_local"}) is True
    assert learned_models_allowed(env={"MCP_DEPLOYMENT_PROFILE": "standalone_local"}) is True
    assert learned_models_allowed(env={"MCP_DEPLOYMENT_PROFILE": "commercial"}) is True
    assert learned_models_allowed(env={"MCP_DEPLOYMENT_PROFILE": "lexical_only"}) is False


def test_learned_models_allowed_unknown_profile_fails_closed():
    """An explicit but UNKNOWN profile forbids learned models (fail-closed),
    symmetric with :func:`commercial_egress_allowed`."""
    assert learned_models_allowed(env={"MCP_DEPLOYMENT_PROFILE": "nonsense"}) is False
    # Symmetry: both siblings fail closed on the same unknown explicit profile.
    assert commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "nonsense"}) is False
    assert learned_models_allowed(
        env={"MCP_DEPLOYMENT_PROFILE": "nonsense"}
    ) is commercial_egress_allowed(env={"MCP_DEPLOYMENT_PROFILE": "nonsense"})


# ---------------------------------------------------------------------------
# Provider-construction enforcement (SemanticIndexer._enforce_commercial_egress_policy)
# ---------------------------------------------------------------------------


def _bare_policy_indexer():
    """A SemanticIndexer with NO heavy __init__ — only the policy method is exercised.

    ``_enforce_commercial_egress_policy`` reads ``os.environ`` and the class-level
    provider set; it constructs no provider or qdrant client, keeping this test
    network-free.
    """
    pytest.importorskip("mcp_server.utils.semantic_indexer")
    from mcp_server.utils.semantic_indexer import SemanticIndexer

    return SemanticIndexer.__new__(SemanticIndexer)


def test_enforcement_unset_profile_allows_voyage_legacy(monkeypatch):
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    # Legacy path: a commercial provider builds without restriction (this is the
    # exact regression the GF1 fix restores).
    _bare_policy_indexer()._enforce_commercial_egress_policy("voyage")


def test_enforcement_explicit_lexical_only_forbids_any_learned_provider(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "lexical_only")
    ix = _bare_policy_indexer()
    with pytest.raises(RuntimeError, match="lexical"):
        ix._enforce_commercial_egress_policy("openai_compatible")
    with pytest.raises(RuntimeError, match="lexical"):
        ix._enforce_commercial_egress_policy("voyage")


def test_enforcement_explicit_commercial_without_optin_raises(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS", raising=False)
    with pytest.raises(RuntimeError, match="egress"):
        _bare_policy_indexer()._enforce_commercial_egress_policy("voyage")


def test_enforcement_explicit_commercial_with_optin_allows(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    ix = _bare_policy_indexer()
    ix._enforce_commercial_egress_policy("voyage")  # opted in: no raise
    ix._enforce_commercial_egress_policy("openai_compatible")  # learned allowed too


def test_enforcement_explicit_fleet_local_allows_local_forbids_commercial(monkeypatch):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    monkeypatch.delenv("MCP_ALLOW_COMMERCIAL_EGRESS", raising=False)
    ix = _bare_policy_indexer()
    ix._enforce_commercial_egress_policy("openai_compatible")  # local learned: allowed
    with pytest.raises(RuntimeError, match="egress"):
        ix._enforce_commercial_egress_policy("voyage")  # commercial egress refused


@pytest.fixture
def summary_opt_in(monkeypatch):
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "shadow")
    monkeypatch.setenv("MCP_SUMMARY_DECISION_PROVIDER", "typesafeai")
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "commercial")
    monkeypatch.setenv("MCP_ALLOW_COMMERCIAL_EGRESS", "1")
    monkeypatch.setenv("TYPESAFE_API_KEY", "offline-only")


@pytest.mark.parametrize("mode", ["off", "unknown", "shadow", "enforce"])
@pytest.mark.parametrize(
    "key,value",
    [
        ("MCP_SUMMARY_DECISION_PROVIDER", "openai"),
        ("MCP_DEPLOYMENT_PROFILE", "fleet_local"),
        ("MCP_ALLOW_COMMERCIAL_EGRESS", "0"),
        ("TYPESAFE_API_KEY", ""),
    ],
)
def test_local_summary_enforce_grants_no_provider_access(
    summary_opt_in, monkeypatch, mode, key, value
):
    from mcp_server.config import settings

    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", mode)
    monkeypatch.setenv(key, value)
    current = settings.summary_decision_mode()
    denied = key != "TYPESAFE_API_KEY"  # The adapter checks the credential at dispatch.
    provider = mode in ("shadow", "enforce") and not denied
    assert settings.summary_decisions_allowed(current) is provider
    assert settings.summary_decisions_enabled(current) is (mode == "enforce" or provider)
    monkeypatch.setenv("MCP_SUMMARY_DECISIONS", "off")
    assert not settings.summary_decisions_enabled(current)


@pytest.mark.parametrize("mode", ["shadow", "enforce"])
@pytest.mark.parametrize(
    "key,value",
    [
        ("MCP_{feature}_DECISIONS", None),
        ("MCP_{feature}_DECISIONS", "off"),
        ("MCP_{feature}_DECISIONS", "unknown"),
        ("MCP_{feature}_DECISION_PROVIDER", "openai"),
        ("MCP_DEPLOYMENT_PROFILE", None),
        ("MCP_DEPLOYMENT_PROFILE", "unknown"),
        ("MCP_DEPLOYMENT_PROFILE", "lexical_only"),
        ("MCP_DEPLOYMENT_PROFILE", "standalone_local"),
        ("MCP_DEPLOYMENT_PROFILE", "fleet_local"),
        ("MCP_ALLOW_COMMERCIAL_EGRESS", None),
        ("MCP_ALLOW_COMMERCIAL_EGRESS", "0"),
        ("MCP_ALLOW_COMMERCIAL_EGRESS", "true"),
        ("commercial_egress_allowed", False),
        ("learned_models_allowed", False),
    ],
)
@pytest.mark.parametrize("feature", ["SUMMARY", "ROLE"])
async def test_denied_decision_never_accesses_provider(
    summary_opt_in, monkeypatch, key, value, mode, feature
):
    import builtins
    import os
    import time

    from mcp_server.config import settings
    from mcp_server.indexing import decision_policy as policy

    monkeypatch.setenv("MCP_ROLE_DECISION_PROVIDER", "typesafeai")
    monkeypatch.setenv("MCP_ROLE_DECISIONS", "shadow")
    monkeypatch.setenv(f"MCP_{feature}_DECISIONS", mode)
    key = key.format(feature=feature)
    if value is None:
        monkeypatch.delenv(key)
    elif value is False:
        monkeypatch.setattr(settings, key, lambda: False)
    else:
        monkeypatch.setenv(key, value)

    original_import = builtins.__import__
    original_get = os.environ.get

    def guard_import(name, *args, **kwargs):
        if name in ("baml_sdk", "baml_bridge"):
            pytest.fail("SDK accessed while denied")
        return original_import(name, *args, **kwargs)

    def guard_get(name, *args, **kwargs):
        if name == "TYPESAFE_API_KEY":
            pytest.fail("credential accessed while denied")
        return original_get(name, *args, **kwargs)

    async def predict(state):
        pytest.fail("fixture invoked while denied")

    monkeypatch.setattr(builtins, "__import__", guard_import)
    monkeypatch.setattr(os.environ, "get", guard_get)
    if feature == "SUMMARY":
        decide = policy.decide_summary
        fixture = policy.SummaryFixture(
            policy.SUMMARY_LAYOUT, {1: policy.Probabilities(0.98, 0.99)}, predict
        )
        kwargs = dict(
            language="python",
            file_content="X = 1",
            slots=[policy.SummarySlot("local", "X", 1, 1)],
        )
    else:
        decide = policy.decide_role
        fixture = policy.RoleFixture(policy.ROLE_LAYOUT, {1: 0.99}, predict)
        kwargs = dict(
            query="X", role="defines", slots=[policy.RoleSlot("local", 0, "a.py", "X = 1")]
        )
    for injection in [None, fixture]:
        decision = await decide(**kwargs, deadline=time.monotonic() + 1, fixture=injection)
        assert decision.reason == ("off" if key == f"MCP_{feature}_DECISIONS" else "denied")
        assert not decision.attempted and not decision.scores and not decision.can_enforce


@pytest.mark.parametrize("profile", ["fleet_local", "standalone_local", "lexical_only", "unknown"])
@pytest.mark.parametrize(
    "url,local",
    [
        ("https://api.openai.com/v1", False),
        ("https://API.OpenAI.com.:443/v1/", False),
        ("https://user@eu.api.openai.com/v1", False),
        ("https://team.openai.azure.com/openai/v1", False),
        ("https://api.cerebras.ai/v1", False),
        ("https://api.anthropic.com/v1", False),
        ("https://openrouter.ai/api/v1", False),
        ("https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1", False),
        ("https://generativelanguage.googleapis.com/v1beta/openai", False),
        ("api.openai.com/v1", False),
        ("http://[broken/v1", False),
        ("https://api\u3002openai\u3002com/v1", False),
        ("https://api\uff61openai\uff61com/v1", False),
        ("http://ai:8002/v1", True),
        ("http://127.0.0.1:9/v1", True),
        ("http://[::1]:8002/v1", True),
        ("http://10.0.0.4:8002/v1", True),
        ("https://vllm.corp.example/v1", True),
        ("https://ec2-1-2-3-4.compute-1.amazonaws.com/v1", True),
        ("https://notopenai.com/v1", True),
        ("https://api.openai.com.corp.example/v1", True),
    ],
)
def test_endpoint_permission_follows_its_destination(profile, url, local):
    from mcp_server.config.settings import endpoint_egress_allowed

    assert endpoint_egress_allowed(url, {"MCP_DEPLOYMENT_PROFILE": profile}) is local
    assert endpoint_egress_allowed(url, {})
    commercial = {"MCP_DEPLOYMENT_PROFILE": "commercial"}
    assert endpoint_egress_allowed(url, commercial) is local
    assert endpoint_egress_allowed(url, {**commercial, "MCP_ALLOW_COMMERCIAL_EGRESS": "1"})


@pytest.mark.parametrize(
    "url, private, declared",
    [
        # Clearly the operator's own.
        ("http://ai:8002/v1", True, True),
        ("http://localhost:8001/v1", True, True),
        ("http://[::1]:8002/v1", True, True),
        ("http://192.168.1.4:8002/v1", True, True),
        ("http://100.64.0.1:8002/v1", True, True),
        ("http://[fd7a:115c:a1e0::1]:8002/v1", True, True),
        ("https://vllm.tail1234.ts.net/v1", True, True),
        ("http://host.docker.internal:8002/v1", True, True),
        ("http://vllm.inference.svc:8002/v1", True, True),
        # Possibly someone else's, until a local deployment profile says otherwise.
        ("https://vllm.corp.example/v1", False, True),
        ("http://8.8.8.8/v1", False, True),
        ("http://134744072/v1", False, True),
        ("https://localhost.corp.example/v1", False, True),
        # Never.
        ("https://api.openai.com/v1", False, False),
        ("https://api\u3002openai\u3002com/v1", False, False),
        ("https://api\uff0eopenai\uff0ecom/v1", False, False),
        ("ai:8002/v1", False, False),
        ("http://[broken/v1", False, False),
    ],
)
def test_only_a_self_hosted_endpoint_needs_no_key(url, private, declared):
    from mcp_server.config.settings import endpoint_is_self_hosted

    assert endpoint_is_self_hosted(url, {}) is private
    assert endpoint_is_self_hosted(url, {"MCP_DEPLOYMENT_PROFILE": "commercial"}) is private
    for profile in ("fleet_local", "standalone_local"):
        assert endpoint_is_self_hosted(url, {"MCP_DEPLOYMENT_PROFILE": profile}) is declared


_KEY_EXAMPLE = re.compile(
    r"""(?:OPENAI|ANTHROPIC|VOYAGE|VOYAGE_AI|CEREBRAS|COHERE|CO|TYPESAFE)_API_KEY"""
    r"""["']?[ \t]*[:=](?!-)[ \t]*"""
    r"""(?:"([^"\n]+)"|'([^'\n]+)'|(op://\S+|<[^>\n]+>|[^\s"'`,;\\]+))"""
)
#: Code that reads the variable, not an example value.
_KEY_LOOKUP = re.compile(r"os\.|process\.")


def _shipped_example_keys() -> dict[str, str]:
    """Every example provider key in the files users copy from, with one place it appears."""
    root = Path(__file__).resolve().parents[1]
    files = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True
    ).stdout.split("\0")
    suffixes = (".example", ".json", ".md", ".ps1", ".sh", ".template", ".yaml", ".yml")
    found: dict[str, str] = {}
    for name in files:
        user_facing = name.endswith(suffixes) or name in ("Makefile", "mcp_server/gateway.py")
        if not user_facing or name.startswith(("archive/", "plans/", "specs/", "tests/")):
            continue
        text = (root / name).read_text(encoding="utf-8", errors="replace")
        for match in _KEY_EXAMPLE.finditer(text):
            value = next(filter(None, match.groups()))
            if not _KEY_LOOKUP.match(value):
                found.setdefault(value, name)
    return found


def test_every_shipped_example_key_is_a_placeholder():
    """Source text must not go out with a key copied unedited from this repository."""
    from mcp_server.config.settings import hosted_api_key

    examples = _shipped_example_keys()
    # The search itself must keep working.
    expected = {
        "local",
        "vllm-local",
        "your-key",
        "your_key",
        "your_api_key_here",
        "your-voyage-ai-key",
        "your-production-voyage-ai-api-key",
        "<your-api-key>",
        "op://<vault>/<voyage-item-uuid>/credential",
    }
    # Report expected names and files, never what was found: it could be a real key.
    missing = expected - examples.keys()
    assert missing == set()
    accepted = sorted({name for value, name in examples.items() if hosted_api_key(value)})
    assert accepted == []


@pytest.mark.parametrize(
    "key", ["", "  ", " Your-Key ", "YOUR_API_KEY", "${KEY:-}", "$KEY", "sk-..."]
)
def test_other_unedited_keys_are_placeholders(key):
    from mcp_server.config.settings import hosted_api_key

    assert hosted_api_key(key) is None


@pytest.mark.parametrize(
    "key",
    [
        # Synthetic, in the shapes providers and self-hosted gateways issue.
        "sk-proj-Ab3_x-xxYz09",
        "sk-ant-api03-local-Q7",
        "pa-your-Zk41",
        "csk-9f8e7d",
        "0123456789abcdef0123456789abcdef",
        "yourcompany-gateway-7",
        "local-gateway-7",
        "keys-7",
        "x",
    ],
)
def test_a_real_looking_key_is_never_a_placeholder(key):
    from mcp_server.config.settings import hosted_api_key

    assert hosted_api_key(key) == key
