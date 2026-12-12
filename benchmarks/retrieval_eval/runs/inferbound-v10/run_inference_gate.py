#!/usr/bin/env python3
"""INFERGATE rollout-gate run (IF-0-INFERGATE-1).

Reproducible driver for the retrieval-rollout gate. It:

1. Loads and *verifies* the BENCHFREEZE-frozen eval set (the freeze gate).
2. Reconstructs the frozen corpus path list from the pinned commit and asserts
   its ``corpus_sha256`` matches ``corpus_manifest.json`` / ``MANIFEST.json``.
3. Probes for live inference services: Qdrant :6333 (TCP), the embedding
   endpoint (TCP), and — crucially — a *functional* rerank probe that POSTs a
   minimal ``rerank.v1`` request and requires a contract-valid response. TCP
   reachability alone is not enough for the reranker.
4. Verifies the live collection's **resident provenance** against the frozen
   corpus (IF-0-INFERLIVEGATE-1). Before any dense/hybrid/rerank arm's metrics
   are allowed to count, the queried Qdrant points must carry a
   ``collection-provenance.v1`` binding whose ``corpus_sha256`` /
   ``indexed_commit`` match the frozen corpus. The fingerprint must match the
   configured production embedding profile. The binding must also record a
   ``point_set_id`` and provider revision. A missing, stale, mixed-run or tampered
   binding records the provider arms ``not_run`` with a ``provenance_mismatch`` reason.
   Check the served model on each query, pin reranker identity from the probe
   through every reply and reverify the resident binding after the run.
5. Runs only the arms that can actually run:
     * ``lexical`` — a real, reproducible BM25-lite ranker over the frozen
       corpus file *paths + names* (NOT file contents). This never sends source
       text off-host, so it trivially satisfies the zero-egress bound.
     * ``dense`` / ``hybrid`` — recorded ``not_run`` with a reason when the live
       embedding provider or Qdrant is unreachable, or when collection-resident
       provenance does not verify against the frozen corpus.
     * ``hybrid_rerank`` — additionally gated on the functional rerank probe: if
       the rerank endpoint is down (or not speaking ``rerank.v1``) it is recorded
       ``not_run`` rather than run as an arm-with-errors, so the gate's decisive
       arm is never scored against a dead reranker. When it *does* run, the
       reranker candidate text is the retrieved **document content** (loaded from
       the pinned corpus commit), not just file paths. No numbers are invented.
6. Computes the verdict IN CODE from the frozen ``decision_algorithm`` in
   ``gate_thresholds.json`` — the verdict is derived, not authored.

Evaluation uses ONLY the non-holdout (``main``) split, per the frozen decision
algorithm. The holdout split is never scored here and never influences tuning.

Usage::

    uv run --no-sync python benchmarks/retrieval_eval/runs/inferbound-v10/run_inference_gate.py

Writes ``result.json`` next to this script.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import socket
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping

from mcp_server.benchmarks.retrieval_eval_harness import (
    PROVENANCE_MIXED_RUN,
    PROVENANCE_PROFILE_MISMATCH,
    PROVENANCE_PROVIDER_MISMATCH,
    PROVENANCE_VERSION,
    ArmSpec,
    InvalidRankingError,
    ProvenanceVerification,
    RetrievalBenchmarkHarness,
    load_frozen_eval,
    verify_collection_provenance,
)

if TYPE_CHECKING:
    from mcp_server.artifacts.semantic_profiles import SemanticProfile

EVAL_DIR = Path("benchmarks/retrieval_eval")
OUT = Path(__file__).with_name("result.json")

# Arms that require a live embedding provider (and, for the fused arms, Qdrant).
PROVIDER_ARMS = ("dense", "hybrid", "hybrid_rerank")


# ---------------------------------------------------------------------------
# Corpus reconstruction (faithful, checksum-verified)
# ---------------------------------------------------------------------------

def reconstruct_corpus(manifest: Mapping[str, Any]) -> List[str]:
    """Rebuild the frozen corpus path list from the pinned commit.

    Uses gitignore-style glob semantics: ``**`` crosses directories, ``*`` does
    not cross ``/``, and a slash-less pattern (e.g. ``*.md``) is anchored at the
    repo root. Verified below against the recorded ``corpus_sha256``.
    """
    globs = manifest["included_globs"]
    commit = manifest["commit"]
    files = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", commit],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()

    regexes = []
    for g in globs:
        if "/" not in g:
            regexes.append(re.compile("^" + re.escape(g).replace(r"\*", "[^/]*") + "$"))
            continue
        parts = g.split("/")
        rx: List[str] = []
        for i, p in enumerate(parts):
            if p == "**":
                rx.append("(?:.*/)?")
            else:
                seg = re.escape(p).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
                rx.append(seg)
                if i < len(parts) - 1:
                    rx.append("/")
        regexes.append(re.compile("^" + "".join(rx) + "$"))

    return sorted({p for p in files if any(r.match(p) for r in regexes)})


def corpus_path_digest(paths: List[str]) -> str:
    return hashlib.sha256("\n".join(paths).encode()).hexdigest()


@lru_cache(maxsize=None)
def load_doc_content(commit: str, path: str, max_chars: int = 4000) -> str:
    """Read a corpus document's *content* from the pinned corpus commit.

    Used as reranker candidate text so ``hybrid_rerank`` reranks on real document
    bodies, not file paths. Content is read from ``git show <commit>:<path>`` so
    it comes from the exact frozen corpus revision (not the working tree), and is
    truncated to bound the request size. Memoized so repeated candidates across
    queries do not re-shell out.
    """
    try:
        out = subprocess.run(
            ["git", "show", f"{commit}:{path}"],
            capture_output=True, text=True, check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return ""
    return out[:max_chars]


# ---------------------------------------------------------------------------
# Lexical arm: BM25-lite over file paths + names (NOT contents)
# ---------------------------------------------------------------------------

_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def tokenize(text: str) -> List[str]:
    """Lowercased tokens from a string, splitting on non-alphanumerics and
    camelCase boundaries. Used identically for corpus paths and queries."""
    out: List[str] = []
    for part in _SPLIT.split(text):
        if not part:
            continue
        for sub in _CAMEL.split(part):
            if sub:
                out.append(sub.lower())
    return out


class BM25PathRanker:
    """A deterministic BM25 ranker over corpus file paths + names.

    Documents are the frozen corpus paths; each document's "text" is the token
    set of its path (directory names, file stem, extension). This is a genuine
    lexical arm but weaker than full-text BM25 — it ranks on identifiers present
    in the path, not file bodies — and by construction sends no source text
    off-host (zero egress).
    """

    k1 = 1.5
    b = 0.75

    def __init__(self, doc_ids: List[str]):
        self.doc_ids = doc_ids
        self.doc_tokens = [tokenize(d) for d in doc_ids]
        self.doc_len = [len(t) for t in self.doc_tokens]
        self.avgdl = (sum(self.doc_len) / len(self.doc_len)) if self.doc_len else 0.0
        self.tf = [Counter(t) for t in self.doc_tokens]
        df: Counter = Counter()
        for toks in self.doc_tokens:
            for term in set(toks):
                df[term] += 1
        n = len(doc_ids)
        self.idf = {
            term: math.log(1 + (n - d + 0.5) / (d + 0.5)) for term, d in df.items()
        }

    def rank(self, query: str) -> List[str]:
        q_terms = tokenize(query)
        scores: List[tuple[float, int]] = []
        for i, (tf, dl) in enumerate(zip(self.tf, self.doc_len)):
            s = 0.0
            for term in q_terms:
                if term not in tf:
                    continue
                idf = self.idf.get(term, 0.0)
                freq = tf[term]
                denom = freq + self.k1 * (1 - self.b + self.b * (dl / self.avgdl if self.avgdl else 0.0))
                s += idf * (freq * (self.k1 + 1)) / denom
            if s > 0.0:
                scores.append((s, i))
        # Deterministic: score desc, then doc-id asc for ties.
        scores.sort(key=lambda x: (-x[0], self.doc_ids[x[1]]))
        return [self.doc_ids[i] for _, i in scores]


# ---------------------------------------------------------------------------
# Live-service probes
# ---------------------------------------------------------------------------

def probe(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class _RerankPin:
    """One reported reranker identity for the probe and every query in a run."""

    def __init__(self) -> None:
        self.identity: Dict[str, str] | None = None

    def observe(self, reply: Mapping[str, Any]) -> None:
        """Reject missing identities or a change from the first response."""
        identity = {}
        for key in ("provider", "model_id", "model_revision"):
            value = reply.get(key)
            if not isinstance(value, str) or value.strip().casefold() in (
                "",
                "unknown",
                "declared",
            ):
                raise InvalidRankingError(f"reranker did not report {key}")
            identity[key] = value
        if self.identity is None:
            self.identity = identity
        elif identity != self.identity:
            raise InvalidRankingError("reranker identity changed during evaluation")


def _checked_rerank_reply(
    request: Dict[str, Any], body: bytes, pin: _RerankPin | None = None
) -> Dict[str, Any]:
    """Validate the wire evidence before EndpointReranker coerces scores to floats."""
    from mcp_server.indexer.reranker import RerankOutcome
    from mcp_server.interfaces.rerank_contracts import (
        RerankRequest,
        RerankResponse,
        validate_rerank_response,
    )

    try:
        raw = json.loads(body)
        response = RerankResponse.from_dict(raw)
        if response.contract_version != request["contract_version"]:
            raise ValueError("unexpected rerank contract")
        validate_rerank_response(RerankRequest.from_dict(request), response)
        # rerank.v1 uses zero as the default for optional aggregate counts.
        # The individual candidate identities and scores are always required.
        if response.candidate_count not in (0, len(response.results)):
            raise ValueError("inconsistent rerank candidate count")
        for item in response.results:
            score = item.score
            if score is not None and (type(score) not in (int, float) or not math.isfinite(score)):
                raise ValueError("invalid rerank score")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise InvalidRankingError("malformed rerank response") from exc

    # Check even failed candidates' replies before applying the error budget.
    (pin or _RerankPin()).observe(raw)
    # An explicit per-candidate failure is a measured provider error. Never
    # allow the adapter's original-order, zero-score fallback into the metrics.
    if response.scored_count not in (0, len(response.results)) or any(
        item.status is not RerankOutcome.SUCCEEDED or item.score is None
        for item in response.results
    ):
        raise RuntimeError("reranker did not score every candidate")
    return raw


def rerank_probe(rerank_url: str, timeout: float = 5.0, *, pin: _RerankPin | None = None) -> bool:
    """Functional probe of the RERANK endpoint (not a bare TCP connect).

    POSTs a minimal, well-formed ``rerank.v1`` request (one candidate) and
    requires a reported provider, model, revision and a successful finite
    score for the echoed candidate id. A rerank
    endpoint that is TCP-reachable but does not actually speak ``rerank.v1``
    (wrong shape, error status, dropped candidate) fails this probe, so
    ``hybrid_rerank`` is never scored against a reranker that cannot serve the
    contract. All imports are lazy so the offline down-path stays dependency-free.
    """
    import urllib.request as _urlreq

    from mcp_server.interfaces.rerank_contracts import RerankCandidate, RerankRequest

    request = RerankRequest(
        request_id="probe-rerank",
        query="rerank endpoint health probe",
        candidates=[
            RerankCandidate(candidate_id="cand-0", text="rerank endpoint health probe candidate")
        ],
        top_k=1,
    ).to_dict()
    try:
        body = json.dumps(request).encode()
        req = _urlreq.Request(rerank_url, data=body, headers={"Content-Type": "application/json"})
        with _urlreq.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator endpoint
            _checked_rerank_reply(request, resp.read(), pin)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not functionally up"
        return False


def not_run_reason(embed_up: bool, qdrant_up: bool, host: str, port: int) -> str:
    """Truthful, probe-derived reason string for the arms that could not run.

    The reason names *which* service was unreachable (never a hardcoded claim),
    so the artifact never asserts a service is down when a probe says it is up.
    """
    missing: List[str] = []
    if not embed_up:
        missing.append(f"embedding endpoint {host}:{port} unreachable")
    if not qdrant_up:
        missing.append("Qdrant localhost:6333 unreachable")
    return (
        "live inference services not fully reachable "
        f"({'; '.join(missing) or 'no service reachable'}). "
        "Dense/fused arms require query+corpus embeddings"
        + (" and a Qdrant vector search" if not qdrant_up else "")
        + ", so they cannot be scored without inventing numbers "
        f"(probe state: embedding_up={embed_up}, qdrant_up={qdrant_up})."
    )


def rerank_not_run_reason(rerank_url: str) -> str:
    """Reason for ``hybrid_rerank`` when embeddings+Qdrant are up but the rerank
    endpoint fails its functional probe.

    Recorded as ``not_run`` (not a ran-arm-with-errors) so the gate's decisive
    arm is never scored against a reranker that cannot serve ``rerank.v1``.
    """
    return (
        "embedding endpoint and Qdrant are reachable, but the rerank endpoint "
        f"{rerank_url} did not pass the functional rerank.v1 probe (endpoint down "
        "or not speaking the rerank wire contract). hybrid_rerank is the arm the "
        "gate decision hinges on, so it is recorded not_run rather than run with "
        "errors — no invented rerank scores."
    )


# ---------------------------------------------------------------------------
# Collection-resident provenance read (INFERLIVEGATE, IF-0-INFERLIVEGATE-1)
# ---------------------------------------------------------------------------


def _production_embedding_profile() -> SemanticProfile:
    """Recompute the producer's current fingerprint, including its input recipe."""
    from mcp_server.artifacts.semantic_profiles import SemanticProfileRegistry
    from mcp_server.config.settings import get_settings

    settings = get_settings()
    return SemanticProfileRegistry.from_raw(
        settings.get_semantic_profiles_config(), settings.get_semantic_default_profile()
    ).get()


def _profile_conflict(
    profile: SemanticProfile,
    *,
    embed_model: str,
    served_model: str,
    embed_dim: int,
    operator_pin: str | None,
) -> str | None:
    """Check the gate's query adapter and any extra pin against the producer."""
    if operator_pin is not None and operator_pin != profile.compatibility_fingerprint:
        return "EXPECTED_PROFILE_FINGERPRINT conflicts with the production profile"
    if profile.vector_dimension != embed_dim:
        return "query vector dimension conflicts with the production profile"
    if profile.model_name not in (embed_model, served_model):
        return "query model conflicts with the production profile"
    # Same aliases as create_embedding_provider for the gate's private adapter.
    compatible = {"openai_compatible", "openai-compatible", "openai", "vllm", "qwen"}
    if profile.provider.strip().lower() not in compatible:
        return "the production profile requires a different embedding provider"
    return None


def read_live_collection_provenance(client: Any, collection: str) -> Dict[str, Any] | None:
    """Read the collection-resident provenance manifest from the live collection.

    The single source of truth for the sentinel id/tag/schema is the producer's
    CANONICAL reader ``mcp_server.utils.semantic_indexer.read_collection_provenance``
    (a module-level function that needs a raw Qdrant ``client`` + collection name
    and does NOT instantiate a full indexer). This gate delegates to it verbatim
    so the reader can never drift from the producer's semantics — in particular,
    a point that is untagged (no ``__provenance__`` marker) or carries the wrong
    ``provenance_version`` is treated as **missing**, exactly as the producer does.

    Only if that canonical reader cannot be imported does this fall back to an
    inline read that enforces the SAME semantics (require the producer's tag on
    the sentinel point and the ``collection-provenance.v1`` schema version). Any
    failure (producer not importable AND unreadable, no sentinel point, wrong
    version) returns ``None`` so :func:`verify_collection_provenance` records a
    truthful ``provenance_missing`` rather than guessing — this reader never
    fabricates a binding.
    """
    try:
        from mcp_server.utils.semantic_indexer import (  # noqa: WPS433 - lazy
            read_collection_provenance,
        )
    except Exception:  # noqa: BLE001 - producer module unavailable; use inline fallback
        return _read_provenance_fallback(client, collection)

    return read_collection_provenance(client, collection)


def _read_provenance_fallback(client: Any, collection: str) -> Dict[str, Any] | None:
    """Inline sentinel read used only when the canonical producer reader is
    unimportable. Enforces the producer's contract: the reserved point must carry
    the ``__provenance__`` tag and the ``collection-provenance.v1`` schema version,
    otherwise the binding is treated as **missing** (returns ``None``)."""
    point_id: Any = 0
    tag = "__provenance__"
    try:
        from mcp_server.utils.semantic_indexer import SemanticIndexer  # noqa: WPS433 - lazy

        point_id = getattr(SemanticIndexer, "PROVENANCE_POINT_ID", point_id)
        tag = getattr(SemanticIndexer, "PROVENANCE_TAG", tag)
    except Exception:  # noqa: BLE001 - use the documented sentinel conventions
        pass

    try:
        points = client.retrieve(
            collection_name=collection,
            ids=[point_id],
            with_payload=True,
        )
    except Exception:  # noqa: BLE001 - no sentinel point / retrieve unsupported
        return None
    for point in points or []:
        payload = dict(getattr(point, "payload", None) or {})
        if not payload.get(tag):
            # Untagged point -> not the provenance sentinel -> missing.
            continue
        manifest = {key: value for key, value in payload.items() if key != tag}
        if manifest.get("provenance_version") != PROVENANCE_VERSION:
            # Wrong/absent schema version -> missing (matches producer semantics).
            return None
        return manifest
    return None


def fuse_file_rankings(rankings: List[List[str]], k: int = 60) -> List[str]:
    """Compact chunk duplicates before assigning one rank per file per channel."""
    scores: Dict[str, float] = {}
    for ranking in rankings:
        for rank, doc in enumerate(dict.fromkeys(ranking), start=1):
            scores[doc] = scores.get(doc, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda doc: (-scores[doc], doc))


class _QueryProvenanceMismatch(InvalidRankingError):
    """Stop the harness even if one bad query would fit the error budget."""


def build_provider_arms(
    corpus: List[str],
    ranker: "BM25PathRanker",
    *,
    embed_base_url: str,
    embed_model: str,
    embed_api_key: str,
    embed_dim: int,
    qdrant_host: str = "localhost",
    qdrant_port: int = 6333,
    qdrant_client: Any = None,
    collection: str,
    rerank_url: str,
    corpus_commit: str,
    top_k: int,
    include_rerank: bool = True,
    rerank_pin: _RerankPin | None = None,
    expected_provider_id: str | None = None,
    expected_provider_revision: str | None = None,
) -> Dict[str, ArmSpec]:
    """Construct the LIVE ``dense`` / ``hybrid`` / ``hybrid_rerank`` arms.

    Every embedding/qdrant/reranker import happens lazily inside this function so
    the offline down-path (this environment) never touches those optional heavy
    dependencies — the driver still imports and produces an artifact when the
    services are down. This is only called when BOTH the embedding endpoint and
    Qdrant probes report up.

    * ``dense`` — embed the query via the OpenAI-compatible provider, then Qdrant
      vector search; map hits back to corpus-relative doc ids.
    * ``hybrid`` — reciprocal-rank fusion of the lexical and dense rankings.
    * ``hybrid_rerank`` — the hybrid candidates reranked via ``EndpointReranker``
      over the ``rerank.v1`` wire contract, using each candidate's **document
      content** (from the pinned corpus commit) as the reranker text — not the
      file path. Only constructed when ``include_rerank`` is True (i.e. the
      functional rerank probe passed).

    All arms are private-endpoint (non-commercial) egress: ``egress=False``.
    """
    import urllib.request as _urlreq

    from qdrant_client import QdrantClient, models

    from mcp_server.indexer.reranker import (
        EndpointReranker,
        SearchResult,
        run_coroutine_sync,
    )
    from mcp_server.interfaces.inference_contracts import EmbeddingItemStatus, ProvenanceAuthority
    from mcp_server.utils.embedding_providers import create_embedding_provider

    provider = create_embedding_provider(
        "openai_compatible",
        embed_model,
        embed_dim,
        api_key=embed_api_key,
        base_url=embed_base_url,
    )
    client = qdrant_client
    if client is None:
        client = QdrantClient(host=qdrant_host, port=qdrant_port)
    corpus_ids = frozenset(corpus)
    live_filter = models.Filter(
        must_not=[
            models.FieldCondition(key=key, match=models.MatchValue(value=True))
            for key in ("__provenance__", "is_deleted")
        ]
    )

    def _embed_query(text: str) -> List[float]:
        response = provider.embed_with_provenance([text], input_type="query")
        if len(response.items) != 1:
            raise RuntimeError("expected one query embedding")
        item = response.items[0]
        if (
            item.index != 0
            or item.status != EmbeddingItemStatus.OK
            or item.error is not None
            or not item.vector
        ):
            raise RuntimeError("incomplete query embedding")

        # The OpenAI-compatible adapter falls back to a declared model when
        # the server omits it. That fallback cannot establish what served this query.
        model = getattr(response, "served_model_id", None)
        if (
            model is None
            or model.authority != ProvenanceAuthority.REPORTED
            or model.value != (expected_provider_id or embed_model)
        ):
            raise _QueryProvenanceMismatch("query embedding served model missing or mismatched")
        # The collection producer uses these two labels when no immutable
        # revision was reported. A concrete revision must match the query.
        if expected_provider_revision not in (None, "declared", "unknown"):
            revision = response.model_revision
            if (
                revision.authority != ProvenanceAuthority.REPORTED
                or revision.value != expected_provider_revision
            ):
                raise _QueryProvenanceMismatch("query embedding model revision mismatched")
        if (
            response.role.value != "query"
            or response.dimension.value != embed_dim
            or len(item.vector) != embed_dim
        ):
            raise _QueryProvenanceMismatch("query embedding role or dimension mismatched")
        if not all(math.isfinite(value) for value in item.vector):
            raise InvalidRankingError("nonfinite query embedding")
        return item.vector

    def _dense_hits(text: str, limit: int) -> List[tuple[str, float]]:
        vector = _embed_query(text)
        files: dict[str, float] = {}
        # Read at most eight pages per query. A file with many chunks should
        # neither multiply its votes nor trigger a scan of the whole collection.
        for page in range(8):
            hits = client.query_points(
                collection_name=collection,
                query=vector,
                query_filter=live_filter,
                with_payload=True,
                limit=limit,
                offset=page * limit,
            ).points
            for hit in hits:
                payload = hit.payload or {}
                if payload.get("__provenance__") or payload.get("is_deleted"):
                    continue
                doc = payload.get("relative_path") or payload.get("file")
                if not isinstance(doc, str) or doc not in corpus_ids:
                    raise InvalidRankingError("vector hit outside the frozen corpus")
                if not math.isfinite(hit.score):
                    raise InvalidRankingError("nonfinite vector score")
                files.setdefault(doc, float(hit.score))
                if len(files) == limit:
                    return list(files.items())
            if len(hits) < limit:
                break
        return list(files.items())

    def dense_arm(query: Mapping[str, Any]) -> List[tuple]:
        return _dense_hits(query["query"], top_k)

    def hybrid_arm(query: Mapping[str, Any]) -> List[str]:
        lex = ranker.rank(query["query"])[:top_k]
        dense = [doc for doc, _ in _dense_hits(query["query"], top_k)]
        return fuse_file_rankings([lex, dense])

    arms: Dict[str, ArmSpec] = {
        "dense": ArmSpec(fn=dense_arm, inference_cost=0.0, egress=False),
        "hybrid": ArmSpec(fn=hybrid_arm, inference_cost=0.0, egress=False),
    }

    if include_rerank:
        pin = rerank_pin or _RerankPin()

        def _transport(request: Dict[str, Any]) -> Dict[str, Any]:
            body = json.dumps(request).encode()
            req = _urlreq.Request(
                rerank_url, data=body, headers={"Content-Type": "application/json"}
            )
            with _urlreq.urlopen(req, timeout=30) as resp:  # noqa: S310 - operator endpoint
                return _checked_rerank_reply(request, resp.read(), pin)

        reranker = EndpointReranker(_transport, provider="endpoint")

        def hybrid_rerank_arm(query: Mapping[str, Any]) -> List[str]:
            fused = hybrid_arm(query)[:top_k]
            results = []
            for doc in fused:
                # Reranker candidate text is the retrieved DOCUMENT CONTENT (read
                # from the pinned corpus commit), not the file path. file_path is
                # kept for mapping the reranked order back to corpus doc ids.
                content = load_doc_content(corpus_commit, doc)
                results.append(
                    SearchResult(
                        file_path=doc,
                        start_line=1,
                        end_line=1,
                        column=0,
                        snippet=content or doc,
                        match_type="semantic",
                        score=0.0,
                        context=None,
                    )
                )
            outcome = run_coroutine_sync(reranker.rerank(query["query"], results, top_k=top_k))
            if not outcome.is_success or outcome.data is None:
                raise RuntimeError("reranker failed")
            rr = outcome.data
            if rr.metadata["partial_failures"] or rr.metadata["scored_count"] != len(fused):
                raise RuntimeError("incomplete rerank result")
            ranked = [item.original_result.file_path for item in rr.results]
            if Counter(ranked) != Counter(fused) or any(
                not math.isfinite(item.rerank_score) for item in rr.results
            ):
                raise InvalidRankingError("invalid reranked candidates or scores")
            return ranked

        arms["hybrid_rerank"] = ArmSpec(fn=hybrid_rerank_arm, inference_cost=0.0, egress=False)

    return arms


# ---------------------------------------------------------------------------
# Verdict, computed FROM the frozen decision algorithm
# ---------------------------------------------------------------------------

def evaluate_arm_predicates(arm: str, arm_result: Dict[str, Any], thr: Mapping[str, Any]) -> Dict[str, Any]:
    """Apply the frozen per-arm predicates to a *ran* arm's metrics.

    Mirrors ``gate_thresholds.json`` ``decision_algorithm``: every depth must
    clear ndcg@10 / mrr / recall@50, plus p95 latency, error-rate,
    zero-result-rate, and egress bounds.
    """
    mq = thr["min_quality"]
    checks: List[Dict[str, Any]] = []

    def need(metric: str) -> float:
        return mq[metric].get(arm)

    for depth, dstats in arm_result["depths"].items():
        # Compare like-for-like: the gate names FIXED-k metrics (ndcg@10 /
        # recall@50), so read those exact keys from the summary rather than the
        # candidate-depth values. mrr is depth-independent.
        for metric in ("ndcg@10", "mrr", "recall@50"):
            floor = need(metric)
            if floor is None:
                continue
            val = dstats[metric]
            checks.append({
                "predicate": f"{metric}@depth{depth}", "value": round(val, 4),
                "floor": floor, "pass": val >= floor,
            })

    checks.append({"predicate": "p95_latency_ms", "value": round(arm_result["latency_p95_ms"], 3),
                   "ceiling": thr["max_latency_ms"]["p95"].get(arm), "pass": arm_result["latency_p95_ms"] <= thr["max_latency_ms"]["p95"].get(arm, float("inf"))})
    checks.append({"predicate": "error_rate", "value": round(arm_result["error_rate"], 4),
                   "ceiling": thr["max_error_rate"], "pass": arm_result["error_rate"] <= thr["max_error_rate"]})
    checks.append({"predicate": "zero_result_rate", "value": round(arm_result["zero_result_rate"], 4),
                   "ceiling": thr["max_zero_result_rate"], "pass": arm_result["zero_result_rate"] <= thr["max_zero_result_rate"]})
    egress_frac = 1.0 if arm_result["egress"] else 0.0
    checks.append({"predicate": "commercial_egress_fraction", "value": egress_frac,
                   "ceiling": thr["max_commercial_egress_fraction"], "pass": egress_frac <= thr["max_commercial_egress_fraction"]})

    return {"checks": checks, "all_pass": all(c["pass"] for c in checks)}


def compute_verdict(thr: Mapping[str, Any], ran: Mapping[str, Any], not_run: Mapping[str, str]) -> Dict[str, Any]:
    """Derive the enum verdict from the frozen decision algorithm.

    default-enable-eligibility is decided ONLY on ``hybrid_rerank``:
      * ready         -> hybrid_rerank ran AND cleared every frozen predicate.
      * rejected      -> hybrid_rerank ran but FAILED a predicate.
      * dark_opt_in   -> hybrid_rerank could not be evaluated (insufficient
                         provider evidence). Learned reranking stays opt-in.
    """
    target = "hybrid_rerank"
    if target in not_run:
        return {
            "verdict": "dark_opt_in",
            "basis": (
                f"{target} not_run ({not_run[target]}); the frozen decision "
                "algorithm's conjunction is unsatisfiable without provider "
                "evidence, so it is not default-enable-eligible. This is "
                "insufficient-evidence, not a measured failure -> dark_opt_in, "
                "not rejected."
            ),
            "target_arm_predicates": None,
        }
    ev = evaluate_arm_predicates(target, ran[target], thr)
    return {
        "verdict": "ready" if ev["all_pass"] else "rejected",
        "basis": f"{target} ran; all_pass={ev['all_pass']} against frozen thresholds.",
        "target_arm_predicates": ev,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    frozen = load_frozen_eval(EVAL_DIR)  # freeze gate

    corpus = reconstruct_corpus(frozen.corpus_manifest)
    digest = corpus_path_digest(corpus)
    corpus_verified = digest == frozen.corpus_sha256
    if not corpus_verified:
        raise SystemExit(
            f"corpus reconstruction mismatch: {digest} != {frozen.corpus_sha256}"
        )

    qdrant_up = probe("localhost", 6333)
    embed_host = os.environ.get("SEMANTIC_EMBEDDING_HOST", "ai")
    embed_port = int(os.environ.get("SEMANTIC_EMBEDDING_PORT", "8001"))
    embed_up = probe(embed_host, embed_port)
    rerank_url = os.environ.get(
        "RERANK_ENDPOINT_URL", f"http://{embed_host}:{embed_port}/rerank"
    )
    # Functional (not TCP-only) rerank probe: the reranker must actually serve
    # the rerank.v1 wire contract for hybrid_rerank to be eligible to run.
    rerank_pin = _RerankPin()
    rerank_up = rerank_probe(rerank_url, pin=rerank_pin)

    # --- lexical arm (runnable offline) ---
    ranker = BM25PathRanker(corpus)
    arms: Dict[str, ArmSpec] = {
        "lexical": ArmSpec(fn=lambda q: ranker.rank(q["query"]), inference_cost=0.0, egress=False)
    }

    # --- provider arms: dense/hybrid RUN iff (a) the embedding endpoint AND
    # Qdrant are both reachable AND (b) the live collection's RESIDENT provenance
    # verifies against the frozen corpus; hybrid_rerank ADDITIONALLY requires the
    # functional rerank probe to pass. Provenance verification is the new gate
    # precondition: even with live services up, an arm's metrics are only counted
    # when the queried Qdrant points prove they were built from the frozen corpus.
    # A missing/stale/mixed-run/tampered binding records the provider arms
    # not_run with a distinct provenance_mismatch reason. Any arm that cannot run
    # gets a truthful reason; arms are never unconditionally marked not_run.
    collection = os.environ.get("SEMANTIC_COLLECTION_NAME", "code-embeddings")
    # A request alias may have an explicit served-model id. Otherwise the
    # effective request model (including the default) is the expected id.
    embed_model = os.environ.get("SEMANTIC_EMBEDDING_MODEL") or "voyage-code-3"
    served_model = os.environ.get("EXPECTED_PROVIDER_ID") or embed_model
    operator_pin = os.environ.get("EXPECTED_PROFILE_FINGERPRINT") or None
    expectations = {
        "expected_collection": collection,
        "expected_point_set_id": os.environ.get("EXPECTED_POINT_SET_ID") or None,
        "expected_provider_id": served_model,
        "expected_provider_revision": os.environ.get("EXPECTED_PROVIDER_REVISION") or None,
    }

    not_run: Dict[str, str] = {}
    provider_ready = embed_up and qdrant_up           # dense + hybrid live probes
    rerank_ready = provider_ready and rerank_up        # hybrid_rerank live probe

    # provenance_verified is tri-state:
    #   "not_applicable" — live provider not reachable, so provenance was never
    #                      evaluated (this offline environment).
    #   False            — provider up but the resident binding did not verify.
    #   True             — resident binding verified against the frozen corpus.
    provenance_verified: Any = "not_applicable"
    provenance_detail: Dict[str, Any] = {
        "evaluated": False,
        "reason": (
            "live embedding provider unreachable, so the collection-resident "
            "provenance was never read or verified; the provider arms are gated on "
            "the live probes first"
        ),
    }
    provenance: ProvenanceVerification | None = None

    if provider_ready:
        base_url = os.environ.get("SEMANTIC_EMBEDDING_BASE_URL") or os.environ.get(
            "OPENAI_API_BASE", f"http://{embed_host}:{embed_port}/v1"
        )
        # Read + verify the live collection's resident provenance BEFORE building
        # any provider arm, so unverified points can never be scored.
        from qdrant_client import QdrantClient  # noqa: WPS433 - lazy; offline path never imports

        prov_client = QdrantClient(host="localhost", port=6333)
        manifest = read_live_collection_provenance(prov_client, collection)
        try:
            profile = _production_embedding_profile()
            embed_dim = int(os.environ.get("SEMANTIC_VECTOR_DIMENSION", "1024"))
        except Exception as exc:  # Configuration errors can contain sensitive profile values.
            provenance = ProvenanceVerification(
                verified=False,
                reason_code=PROVENANCE_PROFILE_MISMATCH,
                detail=f"cannot resolve production embedding profile ({type(exc).__name__})",
                manifest=manifest,
            )
        else:
            # An operator pin can further constrain the run, never replace the
            # producer's current contract with a stable but obsolete fingerprint.
            expectations["expected_profile_fingerprint"] = profile.compatibility_fingerprint
            provenance = verify_collection_provenance(manifest, frozen, **expectations)
            conflict = _profile_conflict(
                profile,
                embed_model=embed_model,
                served_model=served_model,
                embed_dim=embed_dim,
                operator_pin=operator_pin,
            )
            if provenance.verified and conflict:
                provenance = ProvenanceVerification(
                    verified=False,
                    reason_code=PROVENANCE_PROFILE_MISMATCH,
                    detail=conflict,
                    manifest=manifest,
                )
        if provenance.verified:
            pinned = provenance.manifest
            assert pinned is not None
            try:
                arms.update(
                    build_provider_arms(
                        corpus,
                        ranker,
                        embed_base_url=base_url,
                        embed_model=embed_model,
                        expected_provider_id=pinned["provider_id"],
                        expected_provider_revision=pinned["provider_revision"],
                        embed_api_key=os.environ.get("OPENAI_API_KEY", "vllm-local"),
                        embed_dim=embed_dim,
                        qdrant_client=prov_client,
                        collection=collection,
                        rerank_url=rerank_url,
                        corpus_commit=frozen.corpus_manifest["commit"],
                        top_k=100,
                        include_rerank=rerank_ready,
                        rerank_pin=rerank_pin,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - honest failure record, not invented metrics
                reason = (
                    "embedding endpoint, Qdrant, and collection-resident provenance "
                    "all verified, but live provider/reranker construction failed: "
                    f"{type(exc).__name__}: {exc}"
                )
                for a in PROVIDER_ARMS:
                    not_run[a] = reason
            else:
                # dense/hybrid ran; hybrid_rerank only if the functional rerank
                # probe passed. Otherwise not_run (dead reranker != ran-with-errors).
                if not rerank_ready:
                    not_run["hybrid_rerank"] = rerank_not_run_reason(rerank_url)
    else:
        reason = not_run_reason(embed_up, qdrant_up, embed_host, embed_port)
        for a in PROVIDER_ARMS:
            not_run[a] = reason

    # main == non-holdout split, per the frozen decision algorithm.
    try:
        run = RetrievalBenchmarkHarness(frozen, arms).run(split="main")
    except _QueryProvenanceMismatch as exc:
        # The harness aborts on invalid evidence. Recover only the offline arm.
        provenance = ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_PROVIDER_MISMATCH,
            detail=str(exc),
            manifest=pinned,
        )
        run = RetrievalBenchmarkHarness(frozen, {"lexical": arms["lexical"]}).run(split="main")
    else:
        if "dense" in arms:
            # Even without operator-supplied pins, reject any replacement or
            # mutation of the verified build (including a rewritten sentinel).
            provenance = verify_collection_provenance(
                read_live_collection_provenance(prov_client, collection),
                frozen,
                expected_collection=collection,
                expected_point_set_id=pinned["point_set_id"],
                expected_profile_fingerprint=pinned["profile_fingerprint"],
                expected_provider_id=pinned["provider_id"],
                expected_provider_revision=pinned["provider_revision"],
            )
            if provenance.verified and provenance.manifest != pinned:
                provenance = ProvenanceVerification(
                    verified=False,
                    reason_code=PROVENANCE_MIXED_RUN,
                    detail="collection binding changed during evaluation",
                    manifest=provenance.manifest,
                )

    if provenance is not None:
        provenance_verified = provenance.verified
        provenance_detail = {
            "evaluated": True,
            "verified": provenance.verified,
            "reason_code": provenance.reason_code,
            "detail": provenance.detail,
            **expectations,
            "manifest": provenance.manifest,
        }
        if not provenance.verified:
            for name in PROVIDER_ARMS:
                run["arms"].pop(name, None)
                not_run[name] = provenance.not_run_reason

    arm_notes = {
        "lexical": (
            "BM25-lite over corpus file paths+names only (not file contents); "
            "weaker than full-text BM25. Zero source-text egress by construction."
        ),
        "dense": (
            "Dense retrieval: query embedded via the private OpenAI-compatible "
            "endpoint, then Qdrant vector search. Private-endpoint (non-commercial) "
            "egress."
        ),
        "hybrid": (
            "Reciprocal-rank fusion with an independent dense query. Separate arm "
            "rankings are diagnostic comparisons and do not trace this fusion call."
        ),
        "hybrid_rerank": (
            "Hybrid candidates reranked via EndpointReranker (rerank.v1), using "
            "retrieved DOCUMENT CONTENT (from the pinned corpus commit) as the "
            "reranker candidate text, not file paths. Gated on a functional "
            "rerank.v1 endpoint probe. Private-endpoint (non-commercial) egress."
        ),
    }
    arms_ran = {
        name: {
            "metrics": metrics,
            "predicate_eval": evaluate_arm_predicates(name, metrics, frozen.thresholds),
            "note": arm_notes.get(name, ""),
        }
        for name, metrics in run["arms"].items()
    }
    lexical_eval = arms_ran["lexical"]["predicate_eval"]
    verdict = compute_verdict(frozen.thresholds, run["arms"], not_run)

    code_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()

    artifact = {
        "schema": "inference_rollout_run.v1",
        "phase": "INFERGATE",
        "interface": "IF-0-INFERGATE-1",
        "code_commit": code_commit,
        "corpus_commit": frozen.corpus_manifest["commit"],
        "bound_checksums": {
            "dataset_sha256": frozen.dataset_sha256,
            "corpus_sha256": frozen.corpus_sha256,
            "thresholds_sha256": frozen.thresholds_sha256,
        },
        "corpus_reconstruction_verified": corpus_verified,
        "corpus_doc_count": len(corpus),
        "live_services": {
            "qdrant_localhost_6333": qdrant_up,
            f"embedding_endpoint_{embed_host}_{embed_port}": embed_up,
            "rerank_endpoint_functional": rerank_up,
        },
        # Collection-resident provenance gate (IF-0-INFERLIVEGATE-1): a provider
        # arm's metrics count ONLY when the live collection's resident binding
        # verifies against the frozen corpus. Tri-state: true / false /
        # "not_applicable" (provider unreachable, so provenance was never read).
        "provenance_verified": provenance_verified,
        "provenance_check": provenance_detail,
        "reranker_identity": rerank_pin.identity if rerank_up else None,
        "split_evaluated": "main",
        "holdout_used_for_tuning": False,
        "holdout_ids": sorted(frozen.holdout_ids),
        "n_queries_main": run["n_queries"],
        "arms_ran": arms_ran,
        "arms_not_run": not_run,
        "decision_algorithm": frozen.thresholds["decision_algorithm"],
        "verdict": verdict["verdict"],
        "verdict_basis": verdict["basis"],
        "verdict_target_arm_predicates": verdict["target_arm_predicates"],
        "review": frozen.manifest.get("review", {}),
    }

    OUT.write_text(json.dumps(artifact, indent=2) + "\n")
    print(json.dumps({
        "verdict": artifact["verdict"],
        "arms_ran": list(artifact["arms_ran"].keys()),
        "arms_not_run": list(artifact["arms_not_run"].keys()),
        "corpus_verified": corpus_verified,
        "provenance_verified": provenance_verified,
        "code_commit": code_commit,
        "lexical_all_pass": lexical_eval["all_pass"],
    }, indent=2))


if __name__ == "__main__":
    main()
