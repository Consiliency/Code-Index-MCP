"""Negative controls for retaining the original verifier and its runner."""

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import claims_evidence as evidence
from scripts import protocol_receipts as r
from tests import claims_successor_fixture as fx
from tests.test_claims_successor import read, reseal


@pytest.mark.parametrize("phase", ["measure", "progress"])
@pytest.mark.parametrize("change", ["digest", "nonce", "other-log"])
def test_resealed_unrelated_runner(tmp_path, monkeypatch, phase, change):
    manifest = fx.prepare(tmp_path, True)
    name = "verification/verification.json"
    record = r.load(tmp_path / phase / name)
    if change == "digest":
        record["manifest_sha256"] = "e" * 64
    elif change == "nonce":
        record["nonce"] = "e" * 32
    else:
        log = "verification/verification.log"
        reseal(tmp_path, phase, log, {"unrelated": True})
        record["log_sha256"] = r.digest(tmp_path / phase / log)
    reseal(tmp_path, phase, name, record)
    with pytest.raises(r.ReceiptError, match="claims_runner_binding"):
        read(tmp_path, manifest, monkeypatch)


def test_resealed_missing_interpreter(tmp_path, monkeypatch):
    manifest = fx.prepare(tmp_path, False)
    name = "evidence/run.json"
    record = r.load(tmp_path / "measure" / name)
    record["verifier_python"] = str(tmp_path / "absent")
    reseal(tmp_path, "measure", name, record)
    with pytest.raises(r.ReceiptError, match="verifier_python"):
        read(tmp_path, manifest, monkeypatch)


def test_wire_fixture_uses_qualified_harness_bytes():
    from scripts.installed_runtime_smoke import COMPARATOR_SOURCE, SOURCE

    record = {
        "verifier_revision": r.git_revision(Path.cwd()),
        "fixture_sha256": r.projection_digest([SOURCE, COMPARATOR_SOURCE]),
        "config_sha256": r.projection_digest(r.CAPS),
        "caps": r.CAPS,
        "scenarios": {k: list(ids) for k, ids in r.SCENARIOS.items()},
    }
    evidence.verify_wire_harness(record)
    for key in ("fixture_sha256", "config_sha256", "caps", "scenarios"):
        with pytest.raises(r.ReceiptError, match="claims_wire_harness"):
            evidence.verify_wire_harness({**record, key: "1" * 64})


def test_support_scope_cannot_promote_development_metadata(tmp_path: Path) -> None:
    for name in r.CLAIMS_DOCS:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((fx.CHECKOUT / name).read_bytes())
    r.claims_docs(tmp_path)
    support = tmp_path / "docs/SUPPORT_MATRIX.md"
    support.write_text(support.read_text().replace("A development fixture", "A native client", 1))
    with pytest.raises(r.ReceiptError, match="claims_docs_history"):
        r.claims_docs(tmp_path)


@pytest.fixture
def claims_checkout(tmp_path: Path) -> Path:
    for name in r.CLAIMS_DOCS:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((fx.CHECKOUT / name).read_bytes())
    return tmp_path


STAGED, RUNTIME = r.CLAIMS_MATRIX_REVIEWED_TEXT


def edit_matrix(checkout: Path, old: str, new: str) -> Path:
    support = checkout / r.CLAIMS_SUPPORT_MATRIX
    before = support.read_text()
    assert before.count(old) == 1
    support.write_text(before.replace(old, new))
    return support


@pytest.mark.parametrize("name, start, end", [passage[:3] for passage in (STAGED, RUNTIME)])
@pytest.mark.parametrize(
    "added",
    [
        "Same-repo sibling worktrees and non-default branches are fully supported.",
        "Results are authoritative in every readiness state.",
        "The server advertises the July 2026 Tasks extension; Claude Code 2.1.x "
        "negotiates 2026-07-28.",
        "Summary writers may write into a generation while `rebuild` is set.",
        "All listed languages are GA-supported on Windows.",
        "Live thresholds are calibrated.",
        "### Supported clients\n\nRemote Streamable HTTP MCP, Cursor and the PMCP rehearsal "
        "are GA-supported.",
        "Supported clients\n=================",
        "Supported clients\n-----------------",
        " ## Supported clients",
        "##\tSupported clients",
        "<h2>Supported clients</h2>",
        "<!--",
        "```",
        "",
    ],
)
def test_unreviewed_matrix_text_is_refused(
    claims_checkout: Path, name: str, start: bytes, end: bytes, added: str
) -> None:
    edit_matrix(claims_checkout, end.decode(), f"\n\n{added}\n{end.decode()}")
    with pytest.raises(r.ReceiptError, match=f'claims_matrix_reviewed_text: the passage "{name}"'):
        r.claims_docs(claims_checkout)


@pytest.mark.parametrize("name, start, end", [passage[:3] for passage in (STAGED, RUNTIME)])
def test_reviewed_matrix_passage_cannot_be_emptied(
    claims_checkout: Path, name: str, start: bytes, end: bytes
) -> None:
    support = claims_checkout / r.CLAIMS_SUPPORT_MATRIX
    text = support.read_bytes()
    left, right = text.index(start) + len(start), text.index(end)
    support.write_bytes(text[:left] + text[right:])
    with pytest.raises(r.ReceiptError, match=f'claims_matrix_reviewed_text: the passage "{name}"'):
        r.claims_docs(claims_checkout)


def test_reversed_meaning_in_a_passage_is_refused(claims_checkout: Path) -> None:
    edit_matrix(claims_checkout, "**Shadow sends source.**", "**Shadow sends no source.**")
    with pytest.raises(r.ReceiptError, match='the passage "summarization runtime"'):
        r.claims_docs(claims_checkout)


def test_mismatch_says_what_to_do_and_the_new_digest_is_accepted(
    claims_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    support = edit_matrix(
        claims_checkout, STAGED[2].decode(), " One more fact." + STAGED[2].decode()
    )
    with pytest.raises(r.ReceiptError) as refused:
        r.claims_docs(claims_checkout)
    message = str(refused.value)
    for needed in (
        '"staged builds"',
        r.CLAIMS_SUPPORT_MATRIX,
        "Compare each changed sentence with the code",
        "CLAIMS_MATRIX_REVIEWED_TEXT",
        "in the same commit",
        r.CLAIMS_MATRIX_DIGEST_COMMAND,
    ):
        assert needed in message
    assert '"summarization runtime"' not in message

    digest = r.claims_matrix_split(support.read_bytes())[1]["staged builds"]
    monkeypatch.setattr(r, "CLAIMS_MATRIX_REVIEWED_TEXT", ((*STAGED[:3], digest), RUNTIME))
    docs, _ = r.claims_docs(claims_checkout)
    # The whole current file is still hashed, so a run records what it saw.
    assert docs[r.CLAIMS_SUPPORT_MATRIX] == r.digest(support)


def test_digest_command_prints_the_current_digests() -> None:
    *program, flag, code = shlex.split(r.CLAIMS_MATRIX_DIGEST_COMMAND)
    assert (program, flag) == (["uv", "run", "--extra", "dev", "python"], "-c")
    printed = subprocess.run(
        [sys.executable, flag, code], cwd=fx.CHECKOUT, capture_output=True, text=True, check=True
    ).stdout
    assert printed.splitlines() == [
        f"{reviewed}  {name}" for name, _, _, reviewed in r.CLAIMS_MATRIX_REVIEWED_TEXT
    ]


@pytest.mark.parametrize(
    "old, new",
    [
        # Scope, tier, release and install text no receipt allows to change.
        ("remains deferred until a later roadmap phase", "is supported"),
        ("remain beta\n  surfaces", "are GA\n  surfaces"),
        ("| Dart | beta |", "| Dart | GA-supported |"),
        ("(PMCP rehearsal and browser\nnot run)", "(all checks passed)"),
        # Writer fencing is observed by the TOOLS and TASKS receipts.
        ("stores nothing for that batch", "stores that batch"),
        # One reviewed exception is not leave to drop the rule.
        ("still require `ready`, except\nthat a `reindex`", "never require `ready`:\na `reindex`"),
    ],
)
def test_support_matrix_scope_stays_frozen(claims_checkout: Path, old: str, new: str) -> None:
    edit_matrix(claims_checkout, old, new)
    with pytest.raises(r.ReceiptError, match="claims_docs_history: .*CLAIMS_MATRIX_CORRECTIONS"):
        r.claims_docs(claims_checkout)


def test_prompt_pack_stays_frozen_outside_its_corrections(claims_checkout: Path) -> None:
    pack = claims_checkout / r.CLAIMS_PROMPT_PACK
    before = pack.read_text()
    old = "- Must not claim `index_unavailable`.\n"
    assert before.count(old) == 1
    pack.write_text(before.replace(old, ""))
    with pytest.raises(r.ReceiptError, match="claims_docs_history"):
        r.claims_docs(claims_checkout)


@pytest.mark.parametrize(
    "old, new",
    [
        (" Mutating tools\n(`reindex`, ", " Tools\n(`reindex`, "),
        ("\n## V13 Verification Boundary\n", "\n## V13 Verification Boundary\n" * 2),
        ("\n## Summarization runtime (BAML)\n", "\n"),
    ],
)
def test_matrix_passages_keep_their_markers(claims_checkout: Path, old: str, new: str) -> None:
    edit_matrix(claims_checkout, old, new)
    with pytest.raises(r.ReceiptError, match="claims_matrix_markers: .*the passage"):
        r.claims_docs(claims_checkout)


def test_receipt_timestamp_uses_publication_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    tmp_path.chmod(0o700)
    written = 1_800_000_000_000_000_001
    monkeypatch.setattr(r, "time", SimpleNamespace(time_ns=lambda: written))
    path = tmp_path / "wire.json"
    r.publish(path, {"elapsed_ns": 1})
    assert path.stat().st_mtime_ns == written
