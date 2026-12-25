"""Negative controls for retaining the original verifier and its runner."""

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
