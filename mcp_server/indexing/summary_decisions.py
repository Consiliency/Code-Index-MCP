"""Local, conservative evidence for optional summary decisions."""

import ast
import hashlib
import io
import json
import sqlite3
import time
import tokenize
import warnings
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..config import settings
from ..core.repo_context import RepoContext
from ..storage.sqlite_store import ChunkSchemeMismatchError, assert_chunk_scheme_readable
from .decision_policy import SummaryFixture, SummarySlot, decide_summary

_MAX_BYTES = 64 * 1024
_REVISION = "python-v1"


@dataclass
class SummaryWork:
    """Per-operation counters. Calls count provider invocations, including failures."""

    decision_attempts: int = 0
    decision_targets: int = 0
    generation_calls: int = 0
    generation_targets: int = 0
    generated_targets: int = 0
    reused_targets: int = 0
    local_targets: int = 0
    fallback_reasons: dict[str, int] = field(default_factory=dict)

    def fallback(self, reason: str, count: int) -> None:
        """Record a bounded reason code without retaining inputs or errors."""
        self.fallback_reasons[reason] = self.fallback_reasons.get(reason, 0) + count

    def add(self, other: "SummaryWork") -> None:
        """Combine disjoint calls, including calls which produced no writes."""
        for key, value in vars(other).items():
            if key == "fallback_reasons":
                for reason, count in value.items():
                    self.fallback(reason, count)
            else:
                setattr(self, key, getattr(self, key) + value)

    def to_dict(self) -> dict[str, Any]:
        """Return only counts and bounded reason codes."""
        return asdict(self)


@dataclass(frozen=True)
class LocalDescription:
    """Non-authoritative display text, never a generation result."""

    chunk_id: str
    description: str
    origin: str = "local_syntax"
    template_revision: str = _REVISION


@dataclass(frozen=True)
class Evidence:
    """Exact Python span and digests for one selected SQLite target."""

    slot: SummarySlot
    description: str | None
    context: str
    identity: str
    snapshot: str

    def audit(self, text: str, metadata: dict[str, Any]) -> dict[str, str]:
        """Bind the proof to this generation input and its actual output."""
        return {
            "revision": _REVISION,
            "context": self.context,
            "identity": self.identity,
            "binding": _binding(self.context, self.identity, self.snapshot, text, metadata),
        }


def _binding(
    context: str, identity: str, snapshot: str, text: str, metadata: dict[str, Any]
) -> str:
    return _digest(
        context,
        identity,
        snapshot,
        text,
        metadata["llm_model"],
        metadata["profile_id"],
        metadata["provider_name"],
        metadata["prompt_fingerprint"],
    )


@dataclass(frozen=True, repr=False)
class Prior:
    """One verified, transient predecessor and its original attribution."""

    context: str
    identity: str
    source: str
    summary: str
    audit: dict[str, Any]
    digest: str


def generation(ctx: RepoContext) -> str:
    """Bind transient evidence to the admitted repository and physical generation."""
    stat = Path(ctx.sqlite_store.db_path).stat()
    return _digest(
        ctx.repo_id,
        getattr(ctx.registry_entry, "registration_id", None),
        getattr(ctx.registry_entry, "index_generation", None),
        stat.st_dev,
        stat.st_ino,
    )


@dataclass(frozen=True, repr=False)
class Predecessor:
    """One operation-local snapshot bound to a physical index generation."""

    generation: str
    path: str
    rows: tuple[Prior, ...]

    def eligible(
        self, evidence: dict[str, Evidence], profile: str, fingerprint: str, model: str
    ) -> dict[str, Prior]:
        """Refuse ambiguous, context-changing or differently attributed matches."""
        counts = Counter(row.identity for row in self.rows)
        return {
            cid: row
            for cid, item in evidence.items()
            for row in self.rows
            if item.identity == row.identity
            and counts[row.identity] == 1
            and item.context == row.context
            and row.audit["profile_id"] == profile
            and row.audit["llm_model"] == model
            and row.audit["prompt_fingerprint"] == fingerprint
        }


def capture_predecessor(ctx: RepoContext, path: Path) -> Predecessor | None:
    """Copy at most one small file's eligible rows before replacement. Never persist old code."""
    if (
        path.suffix != ".py"
        or not settings.summary_decisions_enabled(settings.summary_decision_mode())
        or ctx.staging
    ):
        return None
    try:
        key = generation(ctx)
        with ctx.sqlite_store._get_connection() as conn:
            assert_chunk_scheme_readable(conn)
            cursor = conn.execute(
                """
                SELECT f.content_hash, c.chunk_id, c.line_start, c.line_end, c.content,
                       cs.summary_text, cs.audit_metadata, cs.llm_model, cs.profile_id,
                       cs.prompt_fingerprint, cs.provider_name, f.id
                FROM files f JOIN code_chunks c ON c.file_id=f.id
                JOIN chunk_summaries cs ON cs.chunk_hash=c.chunk_id AND cs.file_id=f.id
                WHERE f.path=? AND f.language='python' AND c.language='python' AND f.is_deleted=0
                  AND cs.is_authoritative=1 AND cs.provider_name='openai_compatible'
                  AND cs.chunk_start=c.line_start AND cs.chunk_end=c.line_end
                  AND length(cast(c.content AS blob))+length(cast(cs.summary_text AS blob))
                    +length(cast(cs.audit_metadata AS blob)) <= ?
                LIMIT 17""",
                (str(path), _MAX_BYTES),
            )
            rows = []
            remaining = _MAX_BYTES
            for idx, row in enumerate(cursor):
                remaining -= len(json.dumps(tuple(row), ensure_ascii=False).encode())
                if idx >= 16 or remaining < 0:
                    return None
                (
                    source_hash,
                    cid,
                    start,
                    end,
                    content,
                    text,
                    raw,
                    model,
                    profile,
                    fingerprint,
                    provider,
                    file_id,
                ) = row
                audit = json.loads(raw)
                proof = audit.get("summary_evidence", {})
                if (
                    not text.strip()
                    or not model
                    or not profile
                    or not fingerprint
                    or proof.get("revision") != _REVISION
                    or (model, profile, fingerprint, provider)
                    != tuple(
                        audit.get(k)
                        for k in ("llm_model", "profile_id", "prompt_fingerprint", "provider_name")
                    )
                ):
                    continue
                snapshot = _digest(file_id, source_hash, cid, start, end, content)
                if proof["binding"] != _binding(
                    proof["context"], proof["identity"], snapshot, text, audit
                ):
                    continue
                rows.append(
                    Prior(
                        proof["context"], proof["identity"], content, text, audit, proof["binding"]
                    )
                )
        if rows and key == generation(ctx):
            return Predecessor(key, str(path), tuple(rows))
    except (
        ChunkSchemeMismatchError,
        sqlite3.Error,
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        RecursionError,
    ):
        pass
    return None


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _mangled(owner: str, name: str) -> str:
    """Return the attribute Python actually binds for a name in the class body."""
    owner = owner.lstrip("_")
    if not owner or not name.startswith("__") or name.endswith("__"):
        return name
    return f"_{owner}{name}"


def _is_field(owner: str, name: str, methods: set[str]) -> bool:
    """Whether an attribute can only be instance data. Special names bind methods or the class."""
    special = name.startswith("__") and name.endswith("__")
    return not special and _mangled(owner, name) not in methods


def _template(node: ast.stmt, parent: ast.ClassDef | None, generated: bool) -> str | None:
    if isinstance(node, ast.ImportFrom) and len(node.names) == 1:
        name = node.names[0]
        if name.name == name.asname and node.module and not node.level:
            return f"Re-exports {name.name} from {node.module}."
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if (
            isinstance(target, ast.Name)
            and target.id.isupper()
            and isinstance(node.value, ast.Constant)
        ):
            return f"Defines the literal constant {target.id}."
    if not isinstance(node, ast.FunctionDef) or len(node.body) != 1 or node.decorator_list:
        return None
    args = node.args
    if (
        args.defaults
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
        or args.posonlyargs
        or node.type_params
        or node.returns
        or any(a.annotation for a in args.args)
    ):
        return None
    names = [a.arg for a in args.args]
    body = node.body[0]
    if generated and isinstance(body, ast.Return) and isinstance(body.value, ast.Name):
        if names == [body.value.id]:
            return f"Returns {body.value.id} unchanged."
    if parent and (
        parent.bases
        or parent.keywords
        or parent.decorator_list
        or any(
            not isinstance(n, ast.FunctionDef)
            or n.decorator_list
            or n.name in {"__getattribute__", "__getattr__", "__setattr__"}
            for n in parent.body
        )
    ):
        return None
    if node.name.startswith("__"):
        return None
    owner = parent.name if parent else ""
    methods = {
        _mangled(owner, n.name)
        for n in (parent.body if parent else ())
        if isinstance(n, ast.FunctionDef)
    }
    if isinstance(body, ast.Return) and names == ["self"]:
        attr = body.value
        if (
            isinstance(attr, ast.Attribute)
            and isinstance(attr.value, ast.Name)
            and attr.value.id == "self"
            and _is_field(owner, attr.attr, methods)
        ):
            return f"Returns the {attr.attr} field."
    if isinstance(body, ast.Assign) and len(body.targets) == 1 and isinstance(body.value, ast.Name):
        attr = body.targets[0]
        if (
            names == ["self", body.value.id]
            and isinstance(attr, ast.Attribute)
            and isinstance(attr.value, ast.Name)
            and attr.value.id == "self"
            and _is_field(owner, attr.attr, methods)
        ):
            return f"Sets the {attr.attr} field to {body.value.id}."
    return None


def _name(node: ast.stmt) -> str | None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name
    if (
        isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    ):
        return node.targets[0].id
    if isinstance(node, ast.ImportFrom) and len(node.names) == 1:
        return node.names[0].asname or node.names[0].name
    return None


def verified_evidence(
    conn: sqlite3.Connection, file_id: int, path: str, source: str, chunks: Sequence[dict[str, Any]]
) -> dict[str, Evidence]:
    """Match exact indexed Python spans to unique statements in a bounded snapshot."""
    if not source or len(source) > _MAX_BYTES:
        return {}
    try:
        encoded = source.encode()
        if len(encoded) > _MAX_BYTES:
            return {}
        assert_chunk_scheme_readable(conn)
        file = conn.execute(
            "SELECT repository_id, relative_path, content_hash FROM files "
            "WHERE id=? AND path=? AND language='python' AND is_deleted=0",
            (file_id, path),
        ).fetchone()
        if not file or file[2] != hashlib.sha256(encoded).hexdigest():
            return {}
        with warnings.catch_warnings():
            # ast.parse alone accepts duplicate arguments and module returns.
            warnings.simplefilter("error", SyntaxWarning)
            tree = ast.parse(source)
            compile(tree, "<indexed>", "exec", dont_inherit=True)
        tokens = [
            (t.type, t.string, t.start if t.type == tokenize.COMMENT else None)
            for t in tokenize.generate_tokens(io.StringIO(source).readline)
            if t.type != tokenize.NL
        ]
        # Keep comments, directives, indentation, signatures and all other bodies.
        context = _digest(_REVISION, file[0], file[1], path, ast.dump(tree), tokens)
        nodes: list[tuple[ast.stmt, ast.ClassDef | None]] = [(node, None) for node in tree.body]
        nodes.extend(
            (child, node)
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            for child in node.body
        )
        names = Counter((parent.name if parent else "", _name(node)) for node, parent in nodes)
        span_counts = Counter((node.lineno, node.end_lineno) for node, _ in nodes)
        spans = {(node.lineno, node.end_lineno): (node, parent) for node, parent in nodes}
        # Never materialize unbounded or overlapping chunk contents. Compare
        # selected IDs to indexed text only after the cheap span checks.
        rows = conn.execute(
            "SELECT chunk_id, line_start, line_end, language, parent_chunk_id "
            "FROM code_chunks WHERE file_id=? LIMIT 1025",
            (file_id,),
        ).fetchall()
        if len(rows) > 1024:
            return {}
        indexed = {r[0]: tuple(r[1:]) for r in rows}
        result = {}
        generated = source.startswith("# @generated\n")
        for chunk in chunks:
            cid = chunk["chunk_id"]
            start, end = chunk.get("line_start"), chunk.get("line_end")
            if (
                indexed.get(cid) != (start, end, "python", chunk.get("parent_chunk_id"))
                or chunk.get("language") != "python"
                or span_counts[start, end] != 1
                or any(r[0] != cid and r[1] <= end and r[2] >= start for r in rows)
            ):
                continue
            node, parent = spans[start, end]
            name = _name(node)
            scope = parent.name if parent else ""
            if (
                not name
                or names[scope, name] != 1
                or (parent and names["", scope] != 1)
                or getattr(node, "decorator_list", None)
                or not isinstance(chunk.get("content"), str)
                or ast.get_source_segment(source, node) != chunk["content"].strip()
                or not conn.execute(
                    "SELECT 1 FROM code_chunks WHERE file_id=? AND chunk_id=? AND content=?",
                    (file_id, cid, chunk["content"]),
                ).fetchone()
            ):
                continue
            slot = SummarySlot(cid, name, start, end, scope)
            result[cid] = Evidence(
                slot,
                _template(node, parent, generated),
                context,
                _digest(scope, name, ast.dump(node)),
                _digest(file_id, file[2], cid, start, end, chunk["content"]),
            )
        return result
    except (
        ChunkSchemeMismatchError,
        SyntaxError,
        SyntaxWarning,
        ValueError,
        TypeError,
        OverflowError,
        RecursionError,
        tokenize.TokenError,
        sqlite3.Error,
    ):
        return {}


async def partition(
    *,
    mode: settings.DecisionMode,
    chunks: Sequence[dict[str, Any]],
    source: str,
    evidence: dict[str, Evidence],
    work: SummaryWork,
    deadline: float,
    cancel_check: Callable[[], bool] | None,
    fixture: SummaryFixture | None,
    stop_reason: Callable[[], str] | None = None,
    priors: dict[str, Prior] | None = None,
) -> tuple[tuple[LocalDescription, ...], dict[str, Prior]]:
    """Resolve verified targets locally in enforce, or only observe scores in shadow.

    The syntax template or eligible predecessor is the whole proof. Enforce never
    consults a provider, and shadow scores never resolve a target. Ordinary
    generation owns every unresolved target.
    """
    local = []
    reused = {}
    offset = 0
    for _ in range(4):
        if offset == len(chunks):
            break
        if cancel_check and cancel_check():
            work.fallback(stop_reason() if stop_reason else "cancelled", len(chunks) - offset)
            return (), {}
        size = 4 if len(chunks) - offset >= 4 else 1
        ids = [c["chunk_id"] for c in chunks[offset : offset + size]]
        offset += size
        if any(cid not in evidence for cid in ids):
            work.fallback("invalid_context", size)
            continue
        if priors is not None and not any(cid in priors for cid in ids):
            work.fallback("no_prior", size)
            continue
        if priors is None and not any(evidence[cid].description for cid in ids):
            work.fallback("no_template", size)
            continue
        if not settings.summary_decisions_enabled(mode):
            work.fallback("denied", size)
            continue
        if mode is settings.DecisionMode.ENFORCE:
            if deadline - time.monotonic() < 0.001:
                work.fallback("timeout", size)
                continue
            for cid in ids:
                text = evidence[cid].description
                if priors is not None and cid in priors:
                    reused[cid] = priors[cid]
                elif priors is None and text:
                    local.append(LocalDescription(cid, text))
                else:
                    work.fallback("no_template" if priors is None else "no_prior", 1)
            continue
        decision = await decide_summary(
            language="python",
            file_content=source,
            slots=tuple(
                (
                    replace(evidence[cid].slot, prior_diff="Previous chunk:\n" + priors[cid].source)
                    if priors and cid in priors
                    else evidence[cid].slot
                )
                for cid in ids
            ),
            deadline=deadline,
            cancel_check=cancel_check,
            fixture=fixture,
        )
        if decision.attempted:
            work.decision_attempts += 1
            work.decision_targets += size
        if decision.reason == "cancelled":
            work.fallback(
                stop_reason() if stop_reason else "cancelled", size + len(chunks) - offset
            )
            return (), {}
        if decision.reason != "ok" or not decision.thresholds:
            work.fallback("shadow" if decision.reason == "ok" else decision.reason, size)
            continue
        for cid, score in decision.scores:
            text = evidence[cid].description
            if priors is not None:
                if cid in priors and score.cosmetic_diff >= decision.thresholds.cosmetic_diff:
                    work.fallback("shadow_reuse", 1)
                else:
                    work.fallback("low_score" if cid in priors else "no_prior", 1)
            elif text and score.self_describing >= decision.thresholds.self_describing:
                work.fallback("shadow_local", 1)
            else:
                work.fallback("no_template" if not text else "low_score", 1)
    if offset < len(chunks):
        work.fallback("window_limit", len(chunks) - offset)
    work.local_targets += len(local)
    return tuple(local), reused
