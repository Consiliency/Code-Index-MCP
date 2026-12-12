"""Frozen retrieval-benchmark harness (BENCHFREEZE, IF-0-BENCHFREEZE-1).

This module provides the *harness* half of the BENCHFREEZE contract: a freeze
gate that binds a run to a signed, checksummed evaluation set, a set of pure
metric functions (nDCG@k / MRR / Recall@k), and a runner that evaluates
retrieval *arms* at multiple candidate depths.

Design constraints:
- **No live model calls.** Each arm is supplied as an injected callable
  ``arm_fn(query) -> ranked_list_of_doc_ids`` so the harness is fully testable
  with fakes and never needs a live index.
- **No dispatcher instrumentation.** Per-channel diagnostics (the lexical rank
  and dense rank of every fused result) are derived purely from the independent
  single-channel arm outputs the harness already collected. They do not trace
  the candidates or scores used inside a separate fusion call.
- Stdlib + numpy only.

The frozen dataset / manifest / thresholds live under
``benchmarks/retrieval_eval/`` and are owned/curated by a separate lane; this
module only *reads and verifies* them.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

#: Retrieval arms evaluated independently. ``lexical`` and ``dense`` are the
#: single-channel arms from which per-channel diagnostics are derived.
ARMS: Tuple[str, ...] = ("lexical", "dense", "hybrid", "hybrid_rerank")

#: Single-channel arms used for independent rank/score comparisons.
CHANNEL_ARMS: Tuple[str, ...] = ("lexical", "dense")

#: Candidate depths at which each arm is scored.
DEPTHS: Tuple[int, ...] = (20, 50, 100)

#: Fixed cutoffs the frozen gate thresholds name. ``ndcg@10`` and ``recall@50``
#: are ALWAYS computed at these k's, independent of the candidate depth, so the
#: gate compares like-for-like against ``min_quality.ndcg@10`` / ``recall@50``.
#: (The earlier harness scored ndcg/recall at the candidate depth ``d`` and then
#: mislabeled the depth-20 value as ``ndcg@10`` — this constant removes that
#: ambiguity.)
NDCG_FIXED_K = 10
RECALL_FIXED_K = 50

#: The metric keys carrying the fixed-k values in every depth summary.
NDCG_FIXED_KEY = f"ndcg@{NDCG_FIXED_K}"
RECALL_FIXED_KEY = f"recall@{RECALL_FIXED_K}"

#: Frozen eval file names read by :func:`load_frozen_eval`.
QUERIES_FILE = "queries.jsonl"
CORPUS_FILE = "corpus_manifest.json"
THRESHOLDS_FILE = "gate_thresholds.json"
MANIFEST_FILE = "MANIFEST.json"

#: Query-id splits.
SPLIT_MAIN = "main"
SPLIT_HOLDOUT = "holdout"


class FrozenEvalError(RuntimeError):
    """Raised when the freeze gate refuses to run.

    Refusal causes: missing/unreadable MANIFEST, an unsigned review record, or a
    recorded checksum that does not match the actual file bytes.
    """


class HoldoutViolationError(RuntimeError):
    """Raised when a run that must not touch holdout consumed a holdout id."""


class InvalidRankingError(ValueError):
    """A file ranking violates the evaluation contract and cannot be scored."""


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------


def sha256_bytes(data: bytes) -> str:
    """Return the hex sha256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    """Return the hex sha256 of a file's bytes."""
    return sha256_bytes(Path(path).read_bytes())


# ---------------------------------------------------------------------------
# Frozen eval loading + freeze gate
# ---------------------------------------------------------------------------


@dataclass
class FrozenEval:
    """A verified, frozen evaluation set bound to its manifest checksums."""

    eval_dir: Path
    queries: List[Dict[str, Any]]
    corpus_manifest: Dict[str, Any]
    thresholds: Dict[str, Any]
    manifest: Dict[str, Any]
    #: Checksums copied from MANIFEST, re-verified against file bytes on load.
    dataset_sha256: str
    corpus_sha256: str
    thresholds_sha256: str
    holdout_ids: frozenset = field(default_factory=frozenset)

    def query_ids(self, split: Optional[str] = None) -> List[str]:
        """Return query ids, optionally filtered to a split.

        A query whose ``id`` is in the manifest holdout set (or whose
        ``holdout`` field is ``True``) belongs to the holdout split.
        """
        out: List[str] = []
        for q in self.queries:
            qid = q["id"]
            if split is None:
                out.append(qid)
            elif split == self.query_split(q):
                out.append(qid)
        return out

    def query_split(self, query: Mapping[str, Any]) -> str:
        """Resolve the split of a single query record."""
        if query["id"] in self.holdout_ids:
            return SPLIT_HOLDOUT
        if query.get("holdout") is True:
            return SPLIT_HOLDOUT
        return SPLIT_MAIN

    def checksums(self) -> Dict[str, str]:
        """The bound checksums, for stamping into a result object."""
        return {
            "dataset_sha256": self.dataset_sha256,
            "corpus_sha256": self.corpus_sha256,
            "thresholds_sha256": self.thresholds_sha256,
        }


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def load_frozen_eval(eval_dir: str | Path) -> FrozenEval:
    """Load and *verify* the frozen eval set — the freeze gate.

    Refuses (raises :class:`FrozenEvalError`) if:
      * ``MANIFEST.json`` is missing or unreadable,
      * ``review.signed`` is not exactly ``True``, or
      * any recorded sha256 (``dataset_sha256`` / ``thresholds_sha256`` /
        ``corpus_sha256``) does not match the actual file bytes.
    """
    eval_dir = Path(eval_dir)
    manifest_path = eval_dir / MANIFEST_FILE
    if not manifest_path.is_file():
        raise FrozenEvalError(f"MANIFEST missing: {manifest_path}")

    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError) as exc:
        raise FrozenEvalError(f"MANIFEST unreadable: {manifest_path}: {exc}") from exc

    review = manifest.get("review") or {}
    if review.get("signed") is not True:
        raise FrozenEvalError(
            "freeze gate: review.signed is not true " f"(got {review.get('signed')!r})"
        )

    # Verify the byte-checksummed files (dataset + thresholds) against disk.
    # ``corpus_sha256`` is NOT a byte-hash of ``corpus_manifest.json``; it is a
    # digest of the sorted corpus path list, so it is verified separately below.
    expected = {
        "dataset_sha256": eval_dir / QUERIES_FILE,
        "thresholds_sha256": eval_dir / THRESHOLDS_FILE,
    }
    for key, fpath in expected.items():
        recorded = manifest.get(key)
        if not recorded:
            raise FrozenEvalError(f"freeze gate: MANIFEST missing checksum {key!r}")
        if not fpath.is_file():
            raise FrozenEvalError(f"freeze gate: eval file missing: {fpath}")
        actual = sha256_file(fpath)
        if actual != recorded:
            raise FrozenEvalError(
                f"freeze gate: checksum mismatch for {key} "
                f"({fpath.name}): recorded {recorded}, actual {actual}"
            )

    # Cross-check ``corpus_sha256``: MANIFEST.json and corpus_manifest.json must
    # both record the same path-list digest. (corpus_manifest.json's *bytes* are
    # not the digest, so byte-hashing that file would be wrong.)
    corpus_path = eval_dir / CORPUS_FILE
    if not corpus_path.is_file():
        raise FrozenEvalError(f"freeze gate: eval file missing: {corpus_path}")
    corpus_manifest = json.loads(corpus_path.read_text())
    manifest_corpus_sha = manifest.get("corpus_sha256")
    corpus_recorded_sha = corpus_manifest.get("corpus_sha256")
    if not manifest_corpus_sha:
        raise FrozenEvalError("freeze gate: MANIFEST missing checksum 'corpus_sha256'")
    if not corpus_recorded_sha:
        raise FrozenEvalError("freeze gate: corpus_manifest.json missing 'corpus_sha256'")
    if manifest_corpus_sha != corpus_recorded_sha:
        raise FrozenEvalError(
            "freeze gate: corpus_sha256 checksum mismatch: "
            f"MANIFEST {manifest_corpus_sha} != "
            f"corpus_manifest {corpus_recorded_sha}"
        )

    queries = _read_jsonl(eval_dir / QUERIES_FILE)
    thresholds = json.loads((eval_dir / THRESHOLDS_FILE).read_text())
    holdout_ids = frozenset(manifest.get("holdout_query_ids") or manifest.get("holdout_ids") or [])

    return FrozenEval(
        eval_dir=eval_dir,
        queries=queries,
        corpus_manifest=corpus_manifest,
        thresholds=thresholds,
        manifest=manifest,
        dataset_sha256=manifest["dataset_sha256"],
        corpus_sha256=manifest["corpus_sha256"],
        thresholds_sha256=manifest["thresholds_sha256"],
        holdout_ids=holdout_ids,
    )


# ---------------------------------------------------------------------------
# Collection-resident provenance verification (INFERLIVEGATE, IF-0-INFERLIVEGATE-1)
# ---------------------------------------------------------------------------
#
# Lane A (the semantic-index PRODUCER) persists an immutable provenance manifest
# *inside the live Qdrant collection* (not only the local
# ``.index_metadata.json`` the benchmark cannot bind to the queried points). The
# gate reads that collection-resident manifest and verifies it against the frozen
# corpus BEFORE any dense/hybrid/rerank arm's metrics are allowed to count. This
# module owns the verifier (Lane B) so the gate's counting decision is testable
# with a fake manifest and needs no live services.

#: The one accepted provenance schema/version tag. Any other value (or a missing
#: tag) is a tampered/unrecognized binding — its metrics never count.
PROVENANCE_VERSION = "collection-provenance.v1"

#: Keys the ``collection-provenance.v1`` manifest MUST carry. A manifest missing
#: any of these is treated as tampered (schema does not match the contract).
PROVENANCE_REQUIRED_KEYS: Tuple[str, ...] = (
    "provenance_version",
    "collection",
    "indexed_commit",
    "corpus_sha256",
    "profile_fingerprint",
    "provider_id",
    "provider_revision",
    "point_set_id",
    "written_at",
)

#: Required nonblank identities even when the caller supplies no expected value.
#: ``corpus_sha256`` is checked by value below.
PROVENANCE_RECORDED_FIELDS: Tuple[str, ...] = (
    "indexed_commit",
    "profile_fingerprint",
    "provider_revision",
    "point_set_id",
)

#: not_run reason codes, one per distinct failure mode. Each maps a live
#: collection's binding to a truthful, non-overlapping cause.
PROVENANCE_MISSING = "provenance_missing"  # no binding written into the collection
PROVENANCE_STALE = "provenance_stale"  # commit or corpus checksum MISMATCH
PROVENANCE_CORPUS_UNBOUND = "provenance_corpus_unbound"  # corpus_sha256 null/absent
PROVENANCE_MIXED_RUN = "provenance_mixed_run"  # point_set_id != the run's expectation
PROVENANCE_TAMPERED = "provenance_tampered"  # schema/version wrong or fields absent
#: Identity-expectation mismatches: the binding is internally well-formed and
#: frozen-corpus-consistent, but a query-side expectation the run supplied does
#: not match the recorded value. Only fired when an expected value is provided.
PROVENANCE_PROFILE_MISMATCH = "provenance_profile_mismatch"  # embedding profile fingerprint
PROVENANCE_PROVIDER_MISMATCH = "provenance_provider_mismatch"  # provider id/revision
PROVENANCE_COLLECTION_MISMATCH = "provenance_collection_mismatch"  # collection name


@dataclass
class ProvenanceVerification:
    """Result of verifying a live collection's resident provenance manifest.

    ``verified`` is True only when the collection's resident binding proves the
    queried points were built from the *frozen* corpus (matching commit +
    ``corpus_sha256``), with the embedding profile / provider revision recorded
    and, when the run declares an expected ``point_set_id``, the same build id.

    When ``verified`` is False, ``reason_code`` is exactly one of
    :data:`PROVENANCE_MISSING`, :data:`PROVENANCE_TAMPERED`,
    :data:`PROVENANCE_STALE`, :data:`PROVENANCE_CORPUS_UNBOUND`,
    :data:`PROVENANCE_COLLECTION_MISMATCH`, :data:`PROVENANCE_PROFILE_MISMATCH`,
    :data:`PROVENANCE_PROVIDER_MISMATCH`, :data:`PROVENANCE_MIXED_RUN` — the
    distinct per-case cause — and :attr:`not_run_reason` is the operator-facing
    string the gate records for the arm.
    """

    verified: bool
    reason_code: Optional[str]
    detail: str
    manifest: Optional[Dict[str, Any]] = None

    @property
    def not_run_reason(self) -> str:
        """The ``provenance_mismatch`` reason string recorded for a gated arm.

        Names the general ``provenance_mismatch`` class plus the specific
        ``reason_code`` and human detail, so the artifact never asserts a live
        collection is trustworthy when its resident binding does not verify.
        """
        if self.verified:
            return "collection-resident provenance verified against the frozen corpus"
        return f"provenance_mismatch ({self.reason_code}): {self.detail}"


def verify_collection_provenance(
    manifest: Optional[Mapping[str, Any]],
    frozen: "FrozenEval",
    *,
    expected_point_set_id: Optional[str] = None,
    expected_profile_fingerprint: Optional[str] = None,
    expected_provider_id: Optional[str] = None,
    expected_provider_revision: Optional[str] = None,
    expected_collection: Optional[str] = None,
) -> ProvenanceVerification:
    """Verify a live collection's resident provenance against the frozen corpus.

    This is the gate precondition for counting a dense/hybrid/rerank arm's
    metrics: the queried Qdrant points must prove they were built from the exact
    frozen corpus this eval binds. It is a pure function of a manifest dict and
    the loaded :class:`FrozenEval`, so the gate's counting logic is testable with
    a fabricated manifest and no live services.

    What is enforced (in precedence order, so each failure has ONE cause):

    1. **missing** — no resident manifest at all -> :data:`PROVENANCE_MISSING`.
    2. **tampered** — wrong/absent ``provenance_version``, a missing required key,
       or an empty ``indexed_commit`` / ``profile_fingerprint`` /
       ``provider_revision`` / ``point_set_id`` -> :data:`PROVENANCE_TAMPERED`.
    3. **stale** — ``indexed_commit`` != the frozen corpus commit, or a *recorded*
       ``corpus_sha256`` that differs from the frozen ``corpus_sha256``
       -> :data:`PROVENANCE_STALE`.
    4. **corpus-unbound** — ``corpus_sha256`` is null/absent, i.e. the producer
       never bound a corpus to the collection (not a mismatch, an unbound
       binding) -> :data:`PROVENANCE_CORPUS_UNBOUND`.
    5. **collection mismatch** — ``expected_collection`` was supplied and the
       recorded ``collection`` differs -> :data:`PROVENANCE_COLLECTION_MISMATCH`.
    6. **profile mismatch** — ``expected_profile_fingerprint`` was supplied and
       the recorded ``profile_fingerprint`` differs
       -> :data:`PROVENANCE_PROFILE_MISMATCH`.
    7. **provider mismatch** — ``expected_provider_id`` and/or
       ``expected_provider_revision`` was supplied and the recorded
       ``provider_id`` / ``provider_revision`` differs
       -> :data:`PROVENANCE_PROVIDER_MISMATCH`.
    8. **mixed-run** — a run that declares ``expected_point_set_id`` sees a
       collection whose ``point_set_id`` differs -> :data:`PROVENANCE_MIXED_RUN`.

    The identity fields ``collection`` / ``profile_fingerprint`` / ``provider_id``
    / ``provider_revision`` are **value-matched only when the caller supplies the
    corresponding ``expected_*``**. When an expectation is not provided, the field
    is merely required to be recorded (non-empty, per the tampered check) and is
    NOT matched — so an offline gate that lacks the query-side expectations does
    not over-tighten. A collection indexed at the frozen commit/corpus but with a
    DIFFERENT embedding model, or a sentinel copied from another collection,
    verifies OK only when no matching expectation is passed; supply the run's
    expectations to reject those.

    Otherwise the binding is **verified**.
    """
    if not manifest:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_MISSING,
            detail=(
                "no collection-resident provenance manifest was found in the live "
                "collection; the producer did not persist a "
                f"{PROVENANCE_VERSION!r} binding, so the queried points cannot be "
                "bound to the frozen corpus"
            ),
            manifest=None,
        )
    if not isinstance(manifest, Mapping):
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_TAMPERED,
            detail=f"provenance is not a mapping (got {type(manifest).__name__})",
            manifest=None,
        )

    snapshot = dict(manifest)

    version = snapshot.get("provenance_version")
    if version != PROVENANCE_VERSION:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_TAMPERED,
            detail=(
                f"provenance_version {version!r} is not the accepted "
                f"{PROVENANCE_VERSION!r} schema"
            ),
            manifest=snapshot,
        )

    missing_keys = [k for k in PROVENANCE_REQUIRED_KEYS if k not in snapshot]
    if missing_keys:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_TAMPERED,
            detail=f"provenance manifest missing required keys: {missing_keys}",
            manifest=snapshot,
        )

    for field_name in PROVENANCE_RECORDED_FIELDS:
        value = snapshot[field_name]
        if not isinstance(value, str) or not value.strip():
            return ProvenanceVerification(
                verified=False,
                reason_code=PROVENANCE_TAMPERED,
                detail=f"provenance manifest field {field_name!r} must be a nonblank string",
                manifest=snapshot,
            )

    expected_commit = frozen.corpus_manifest.get("commit")
    indexed_commit = snapshot.get("indexed_commit")
    if expected_commit and indexed_commit != expected_commit:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_STALE,
            detail=(
                f"collection indexed_commit {indexed_commit!r} != frozen corpus "
                f"commit {expected_commit!r}; the queried points were built from a "
                "different revision than the frozen corpus"
            ),
            manifest=snapshot,
        )

    corpus_sha = snapshot.get("corpus_sha256")
    if not corpus_sha:
        # The producer did not bind a corpus to the collection at all. This is an
        # UNBOUND binding, not a mismatch — classify it honestly so it is never
        # conflated with a real stale (commit/corpus) mismatch.
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_CORPUS_UNBOUND,
            detail=(
                f"collection corpus_sha256 is {corpus_sha!r} (null/absent); the "
                "producer wrote a provenance binding but never recorded a corpus "
                "digest, so the queried points cannot be bound to the frozen corpus"
            ),
            manifest=snapshot,
        )
    if corpus_sha != frozen.corpus_sha256:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_STALE,
            detail=(
                f"collection corpus_sha256 {corpus_sha!r} != frozen corpus_sha256 "
                f"{frozen.corpus_sha256!r}; the indexed corpus does not match the "
                "frozen dataset this gate binds"
            ),
            manifest=snapshot,
        )

    if expected_collection is not None and snapshot.get("collection") != expected_collection:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_COLLECTION_MISMATCH,
            detail=(
                f"collection {snapshot.get('collection')!r} != this run's expected "
                f"collection {expected_collection!r}; the resident binding belongs "
                "to a different collection than the one this run scored"
            ),
            manifest=snapshot,
        )

    if (
        expected_profile_fingerprint is not None
        and snapshot.get("profile_fingerprint") != expected_profile_fingerprint
    ):
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_PROFILE_MISMATCH,
            detail=(
                f"collection profile_fingerprint {snapshot.get('profile_fingerprint')!r} "
                f"!= this run's expected profile_fingerprint {expected_profile_fingerprint!r}; "
                "the points were embedded under a different embedding profile than "
                "the run's query side"
            ),
            manifest=snapshot,
        )

    if expected_provider_id is not None and snapshot.get("provider_id") != expected_provider_id:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_PROVIDER_MISMATCH,
            detail=(
                f"collection provider_id {snapshot.get('provider_id')!r} != this "
                f"run's expected provider_id {expected_provider_id!r}; the points "
                "were embedded by a different provider than the run's query side"
            ),
            manifest=snapshot,
        )

    if (
        expected_provider_revision is not None
        and snapshot.get("provider_revision") != expected_provider_revision
    ):
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_PROVIDER_MISMATCH,
            detail=(
                f"collection provider_revision {snapshot.get('provider_revision')!r} "
                f"!= this run's expected provider_revision {expected_provider_revision!r}; "
                "the points were embedded by a different provider revision than the "
                "run's query side"
            ),
            manifest=snapshot,
        )

    if expected_point_set_id is not None and snapshot.get("point_set_id") != expected_point_set_id:
        return ProvenanceVerification(
            verified=False,
            reason_code=PROVENANCE_MIXED_RUN,
            detail=(
                f"collection point_set_id {snapshot.get('point_set_id')!r} != this "
                f"run's expected point_set_id {expected_point_set_id!r}; the "
                "collection mixes a different index build than the run scores"
            ),
            manifest=snapshot,
        )

    return ProvenanceVerification(
        verified=True,
        reason_code=None,
        detail=(
            "collection-resident provenance verified against the frozen corpus "
            f"(indexed_commit {indexed_commit}, corpus_sha256 matches, "
            f"profile {snapshot.get('profile_fingerprint')!r}, "
            f"provider_revision {snapshot.get('provider_revision')!r})"
        ),
        manifest=snapshot,
    )


# ---------------------------------------------------------------------------
# Metrics (pure functions)
# ---------------------------------------------------------------------------


def _check_file_ids(ranked_ids: Sequence[str]) -> None:
    """Require a file ranking, after any per-channel chunk aggregation."""
    if isinstance(ranked_ids, (str, bytes)) or any(
        not isinstance(doc, str) or not doc.strip() for doc in ranked_ids
    ):
        raise InvalidRankingError("expected a sequence of nonempty file IDs")
    if len(set(ranked_ids)) != len(ranked_ids):
        raise InvalidRankingError("duplicate file ID in evaluated ranking")


def _gain(rel: float) -> float:
    """Exponential relevance gain ``2**rel - 1`` (binary rel reduces to 1)."""
    return float((2.0 ** float(rel)) - 1.0)


def dcg_at_k(ranked_ids: Sequence[str], relevance: Mapping[str, float], k: int) -> float:
    """Discounted cumulative gain over the top ``k`` of ``ranked_ids``.

    ``relevance`` maps doc-id -> graded relevance; unlisted docs are 0.
    """
    _check_file_ids(ranked_ids)
    total = 0.0
    for i, doc_id in enumerate(ranked_ids[:k]):
        rel = relevance.get(doc_id, 0.0)
        if rel:
            total += _gain(rel) / np.log2(i + 2)  # rank i -> log2(i+2)
    return float(total)


def ndcg_at_k(ranked_ids: Sequence[str], relevance: Mapping[str, float], k: int) -> float:
    """Normalized DCG@k. Returns 0.0 when there is no attainable gain."""
    actual = dcg_at_k(ranked_ids, relevance, k)
    ideal_order = sorted(relevance.values(), reverse=True)
    idcg = 0.0
    for i, rel in enumerate(ideal_order[:k]):
        if rel:
            idcg += _gain(rel) / np.log2(i + 2)
    if idcg <= 0.0:
        return 0.0
    return actual / idcg


def reciprocal_rank(ranked_ids: Sequence[str], relevant_ids: Iterable[str]) -> float:
    """Reciprocal rank of the first relevant doc (1-indexed); 0 if none."""
    _check_file_ids(ranked_ids)
    relevant = set(relevant_ids)
    for i, doc_id in enumerate(ranked_ids):
        if doc_id in relevant:
            return 1.0 / (i + 1)
    return 0.0


def recall_at_k(ranked_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    """Fraction of relevant docs retrieved in the top ``k``."""
    _check_file_ids(ranked_ids)
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    hits = sum(1 for doc_id in ranked_ids[:k] if doc_id in relevant)
    return hits / len(relevant)


def percentile(values: Sequence[float], p: float) -> float:
    """The ``p``-th percentile (p in [0,100]); 0.0 for an empty input."""
    if not values:
        return 0.0
    return float(np.percentile(np.asarray(values, dtype=float), p))


# ---------------------------------------------------------------------------
# Arm output normalization + per-channel diagnostics
# ---------------------------------------------------------------------------


def _normalize_ranking(raw: Any) -> Tuple[List[str], Dict[str, float]]:
    """Normalize an arm's raw output into ``(ranked_ids, scores)``.

    Accepts either a list of doc-ids, or a list of ``(doc_id, score)`` pairs /
    ``{"doc_id":..., "score":...}`` dicts. Scores are optional.
    """
    if isinstance(raw, (str, bytes, Mapping)):
        raise InvalidRankingError("expected a sequence of file hits")
    ranked: List[str] = []
    scores: Dict[str, float] = {}
    for item in raw:
        if isinstance(item, Mapping):
            doc_id, score = item.get("doc_id"), item.get("score")
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            doc_id, score = item
        else:
            doc_id, score = item, None
        ranked.append(doc_id)
        if score is not None:
            if not isinstance(doc_id, str) or not math.isfinite(float(score)):
                raise InvalidRankingError("invalid file ID or nonfinite score")
            scores[doc_id] = float(score)
    _check_file_ids(ranked)
    return ranked, scores


@dataclass
class _ChannelRun:
    """A single-channel arm's per-query ranking, used for diagnostics."""

    ranks: Dict[str, int]  # doc_id -> 1-indexed rank
    scores: Dict[str, float]


def _per_channel_diagnostics(
    fused_ids: Sequence[str],
    channels: Mapping[str, _ChannelRun],
) -> Dict[str, Dict[str, Any]]:
    """For each fused doc, attach its rank/score in each single-channel arm.

    The "lexical rank" of a fused result is simply its rank in the lexical arm's
    output — derived, not instrumented.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for doc_id in fused_ids:
        entry: Dict[str, Any] = {}
        for chan in CHANNEL_ARMS:
            run = channels.get(chan)
            if run is None:
                entry[f"{chan}_rank"] = None
                entry[f"{chan}_score"] = None
            else:
                entry[f"{chan}_rank"] = run.ranks.get(doc_id)
                entry[f"{chan}_score"] = run.scores.get(doc_id)
        out[doc_id] = entry
    return out


# ---------------------------------------------------------------------------
# Holdout safety
# ---------------------------------------------------------------------------


def assert_no_holdout(consumed_query_ids: Iterable[str], holdout_ids: Iterable[str]) -> None:
    """Assert a (tuning) run did not consume any reserved holdout id.

    Raises :class:`HoldoutViolationError` naming the offending ids.
    """
    consumed = set(consumed_query_ids)
    leaked = sorted(consumed & set(holdout_ids))
    if leaked:
        raise HoldoutViolationError(f"tuning run touched reserved holdout ids: {leaked}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


@dataclass
class ArmSpec:
    """An injected arm: its result callable plus cost/egress accounting.

    ``fn`` maps a query record (dict) to a ranked list of doc-ids (or
    ``(doc_id, score)`` pairs). ``inference_cost`` and ``egress`` are supplied by
    the caller — the harness never infers them.
    """

    fn: Callable[[Mapping[str, Any]], Any]
    inference_cost: float = 0.0
    egress: bool = False


class RetrievalBenchmarkHarness:
    """Evaluates injected arms over a frozen eval set at multiple depths.

    The harness performs no live retrieval; it calls each :class:`ArmSpec.fn`
    and scores the returned ranking. Per-channel diagnostics for fused arms are
    derived from the ``lexical`` and ``dense`` single-channel arms.
    """

    def __init__(
        self, frozen: FrozenEval, arms: Mapping[str, ArmSpec], depths: Sequence[int] = DEPTHS
    ):
        self.frozen = frozen
        self.arms = dict(arms)
        self.depths = list(depths)

    # -- query relevance helpers -------------------------------------------

    @staticmethod
    def _relevance(query: Mapping[str, Any]) -> Dict[str, float]:
        """Graded relevance map for a query.

        Supports ``relevant`` as a {doc_id: grade} map, or ``relevant_doc_ids`` /
        ``relevant_ids`` as a list of doc ids (each graded 1).
        """
        rel = query.get("relevant")
        if isinstance(rel, Mapping):
            return {k: float(v) for k, v in rel.items()}
        ids = (
            query.get("relevant_doc_ids") or query.get("relevant_ids") or (list(rel) if rel else [])
        )
        return {doc_id: 1.0 for doc_id in ids}

    # -- the run -----------------------------------------------------------

    def run(self, split: Optional[str] = SPLIT_MAIN) -> Dict[str, Any]:
        """Run every configured arm at every depth over ``split``.

        Returns a JSON-serializable result object carrying per-arm/per-depth
        metrics, latency percentiles, cost/egress, per-channel diagnostics, the
        consumed query-id split, and the bound MANIFEST checksums.
        """
        queries = [
            q for q in self.frozen.queries if split is None or self.frozen.query_split(q) == split
        ]
        consumed_ids = [q["id"] for q in queries]

        # Compare fused results with independent rankings for the same query.
        channel_cache: Dict[str, Dict[str, _ChannelRun]] = {c: {} for c in CHANNEL_ARMS}

        arm_results: Dict[str, Any] = {}
        per_channel: Dict[str, Dict[str, Any]] = {}

        # Order arms so single-channel arms run before fused arms.
        ordered = [a for a in ARMS if a in self.arms] + [a for a in self.arms if a not in ARMS]

        for arm_name in ordered:
            spec = self.arms[arm_name]
            depth_stats = {d: _DepthAccumulator(depth=d) for d in self.depths}
            latencies: List[float] = []
            errors = 0
            zero_results = 0

            for query in queries:
                qid = query["id"]
                relevance = self._relevance(query)
                relevant_ids = set(relevance.keys())

                t0 = time.perf_counter()
                try:
                    raw = spec.fn(query)
                except InvalidRankingError:
                    # Broken evidence invalidates the run, even below the error-rate budget.
                    raise
                except Exception:  # noqa: BLE001 - error rate is a measured metric
                    errors += 1
                    latencies.append((time.perf_counter() - t0) * 1000.0)
                    for d in self.depths:
                        depth_stats[d].add_error()
                    continue
                latencies.append((time.perf_counter() - t0) * 1000.0)

                ranked_ids, scores = _normalize_ranking(raw)
                if not ranked_ids:
                    zero_results += 1

                # Cache single-channel rankings for later comparison.
                if arm_name in CHANNEL_ARMS:
                    ranks = {doc_id: i + 1 for i, doc_id in enumerate(ranked_ids)}
                    channel_cache[arm_name][qid] = _ChannelRun(ranks=ranks, scores=scores)

                # Per-channel diagnostics for fused arms.
                if arm_name not in CHANNEL_ARMS and any(channel_cache[c] for c in CHANNEL_ARMS):
                    channels = {
                        c: run
                        for c in CHANNEL_ARMS
                        if (run := channel_cache[c].get(qid)) is not None
                    }
                    if channels:
                        per_channel.setdefault(arm_name, {})[qid] = _per_channel_diagnostics(
                            ranked_ids, channels
                        )

                # Fixed-k metrics named by the frozen thresholds: computed ONCE
                # per query at their fixed cutoff, independent of candidate depth.
                ndcg_fixed = ndcg_at_k(ranked_ids, relevance, NDCG_FIXED_K)
                recall_fixed = recall_at_k(ranked_ids, relevant_ids, RECALL_FIXED_K)
                rr = reciprocal_rank(ranked_ids, relevant_ids)

                for d in self.depths:
                    depth_stats[d].add(
                        ndcg_fixed=ndcg_fixed,
                        recall_fixed=recall_fixed,
                        ndcg_depth=ndcg_at_k(ranked_ids, relevance, d),
                        recall_depth=recall_at_k(ranked_ids, relevant_ids, d),
                        rr=rr,
                        zero_result=(len(ranked_ids) == 0),
                    )

            n = len(queries)
            arm_results[arm_name] = {
                "egress": bool(spec.egress),
                "inference_cost": float(spec.inference_cost),
                "error_rate": (errors / n) if n else 0.0,
                "zero_result_rate": (zero_results / n) if n else 0.0,
                "latency_p50_ms": percentile(latencies, 50),
                "latency_p95_ms": percentile(latencies, 95),
                "depths": {str(d): depth_stats[d].summary() for d in self.depths},
            }

        result: Dict[str, Any] = {
            "schema": "retrieval_eval_result.v1",
            "split": split,
            "consumed_query_ids": consumed_ids,
            "n_queries": len(queries),
            "arms": arm_results,
            "per_channel": per_channel,
            "holdout_ids": sorted(self.frozen.holdout_ids),
            # Bound checksums make a result traceable to the frozen dataset.
            **self.frozen.checksums(),
            "review": self.frozen.manifest.get("review", {}),
        }
        return result


@dataclass
class _DepthAccumulator:
    """Accumulates metric values for one candidate depth across queries.

    Two families of metric are tracked and reported under EXPLICIT, distinct
    keys so nothing is mislabeled:

    * Fixed-k metrics named by the frozen gate thresholds — ``ndcg@10`` and
      ``recall@50`` — computed at their fixed cutoff regardless of this
      accumulator's candidate ``depth``. These are what the gate compares
      against ``min_quality.ndcg@10`` / ``recall@50``.
    * Per-depth metrics — ``ndcg@{depth}`` and ``recall@{depth}`` — the quality
      at this accumulator's candidate depth, kept for diagnostics.

    ``mrr`` is depth-independent (reciprocal rank scans the full ranking).
    """

    depth: int
    ndcg_fixed: List[float] = field(default_factory=list)
    recall_fixed: List[float] = field(default_factory=list)
    ndcg_depth: List[float] = field(default_factory=list)
    recall_depth: List[float] = field(default_factory=list)
    rrs: List[float] = field(default_factory=list)
    zero_results: int = 0
    errors: int = 0

    def add(
        self,
        ndcg_fixed: float,
        recall_fixed: float,
        ndcg_depth: float,
        recall_depth: float,
        rr: float,
        zero_result: bool,
    ) -> None:
        self.ndcg_fixed.append(ndcg_fixed)
        self.recall_fixed.append(recall_fixed)
        self.ndcg_depth.append(ndcg_depth)
        self.recall_depth.append(recall_depth)
        self.rrs.append(rr)
        if zero_result:
            self.zero_results += 1

    def add_error(self) -> None:
        self.errors += 1

    def summary(self) -> Dict[str, float]:
        def mean(xs: List[float]) -> float:
            return float(np.mean(xs)) if xs else 0.0

        scored = len(self.ndcg_fixed)
        total = scored + self.errors
        return {
            # Fixed-k metrics the gate thresholds name (depth-independent).
            NDCG_FIXED_KEY: mean(self.ndcg_fixed),
            RECALL_FIXED_KEY: mean(self.recall_fixed),
            # Per-depth metrics at this accumulator's candidate depth.
            f"ndcg@{self.depth}": mean(self.ndcg_depth),
            f"recall@{self.depth}": mean(self.recall_depth),
            "mrr": mean(self.rrs),
            "zero_result_rate": (self.zero_results / total) if total else 0.0,
            "error_rate": (self.errors / total) if total else 0.0,
            "n_scored": scored,
        }
