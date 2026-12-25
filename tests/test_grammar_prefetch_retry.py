"""Retry policy of ``mcp-index grammars prefetch`` (Consiliency/Code-Index-MCP#131).

The fake downloader raises errors shaped exactly like tree-sitter-language-pack
1.20's native downloader (a ``RuntimeError`` whose text carries the full URL),
and a fake clock makes the backoff observable without sleeping.
"""

from __future__ import annotations

import logging

import pytest
from click.testing import CliRunner

from mcp_server.utils import grammar_cache
from mcp_server.utils.grammar_cache import (
    PREFETCH_ATTEMPTS,
    PREFETCH_DEADLINE_SECONDS,
    GrammarPrefetchError,
    classify_download_error,
)

MANIFEST = (
    "https://github.com/xberg-io/tree-sitter-language-pack/releases/download/v1.20.0/parsers.json"
)
SECRET = "token=super-secret-value"


def _http_error(status: int) -> RuntimeError:
    return RuntimeError(
        f"Download error: Failed to fetch manifest from {MANIFEST}?{SECRET}: http status: {status}"
    )


class _FakeDownloader:
    def __init__(self, *outcomes: BaseException | None) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[list[str]] = []

    def __call__(self, names: list[str]) -> None:
        self.calls.append(list(names))
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if outcome is not None:
            raise outcome


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _prefetch(downloader, clock, **kwargs):
    return grammar_cache.prefetch(
        ["python", "rust"],
        downloader=downloader,
        sleep=clock.sleep,
        clock=clock,
        jitter=kwargs.pop("jitter", lambda: 1.0),
        **kwargs,
    )


def test_a_504_then_success_passes_after_one_retry(caplog):
    downloader = _FakeDownloader(_http_error(504), None)
    clock = _FakeClock()

    with caplog.at_level(logging.WARNING, logger="mcp_server.utils.grammar_cache"):
        assert _prefetch(downloader, clock) == ["python", "rust"]

    assert downloader.calls == [["python", "rust"], ["python", "rust"]]
    assert len(clock.sleeps) == 1
    assert "attempt 1/5 failed (HTTP 504 for " + MANIFEST + ")" in caplog.text
    assert "super-secret-value" not in caplog.text


def test_a_persistent_504_fails_after_the_attempt_bound_within_the_time_bound(caplog):
    downloader = _FakeDownloader(_http_error(504))
    clock = _FakeClock()

    with caplog.at_level(logging.WARNING, logger="mcp_server.utils.grammar_cache"):
        with pytest.raises(GrammarPrefetchError) as raised:
            _prefetch(downloader, clock)

    assert len(downloader.calls) == PREFETCH_ATTEMPTS == 5
    assert raised.value.attempts == 5
    assert raised.value.failure.status == 504
    assert (
        str(raised.value) == f"grammar download failed after 5 attempts (HTTP 504 for {MANIFEST})"
    )
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    # Exponential backoff, worst-case jitter: 4 + 8 + 16 + 32 seconds.
    assert clock.sleeps == [4.0, 8.0, 16.0, 32.0]
    assert clock.now <= PREFETCH_DEADLINE_SECONDS
    assert caplog.text.count("retrying in") == 4
    assert "super-secret-value" not in caplog.text + str(raised.value)


def test_jitter_keeps_each_delay_within_half_to_full_backoff():
    clock = _FakeClock()
    with pytest.raises(GrammarPrefetchError):
        _prefetch(_FakeDownloader(_http_error(503)), clock, jitter=lambda: 0.0)
    assert clock.sleeps == [2.0, 4.0, 8.0, 16.0]


def test_a_404_fails_immediately_without_retrying():
    downloader = _FakeDownloader(_http_error(404))
    clock = _FakeClock()

    with pytest.raises(GrammarPrefetchError) as raised:
        _prefetch(downloader, clock)

    assert len(downloader.calls) == 1
    assert clock.sleeps == []
    assert raised.value.attempts == 1
    assert str(raised.value) == f"grammar download failed (HTTP 404 for {MANIFEST}); not retried"


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Checksum mismatch for 'python': expected abc, got def"),
        type("ChecksumMismatchError", (RuntimeError,), {})("bundle digest differs"),
        _http_error(403),
        RuntimeError("Download error: grammar 'nope' is not in the download manifest"),
    ],
)
def test_checksum_mismatches_and_other_failures_are_never_retried(error):
    downloader = _FakeDownloader(error)
    clock = _FakeClock()

    with pytest.raises(GrammarPrefetchError):
        _prefetch(downloader, clock)

    assert len(downloader.calls) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize(
    "error",
    [
        _http_error(408),
        _http_error(429),
        _http_error(500),
        _http_error(502),
        # Real tree-sitter-language-pack 1.20 messages (#132 review N4).
        RuntimeError(
            f"Download error: Failed to fetch manifest from {MANIFEST}: io: Connection refused"
        ),
        RuntimeError(
            f"Download error: Failed to fetch manifest from {MANIFEST}: io: failed to lookup "
            "address information: Name or service not known"
        ),
        RuntimeError(
            f"Download error: Failed to download {MANIFEST}: dns error: Temporary failure in "
            "name resolution"
        ),
        RuntimeError(
            f"Download error: Failed to fetch manifest from {MANIFEST}: "
            "io: Connection reset by peer (os error 104)"
        ),
        RuntimeError(f"Download error: Failed to download {MANIFEST}: io: timed out"),
    ],
)
def test_transient_failures_are_retried(error):
    downloader = _FakeDownloader(error, None)
    clock = _FakeClock()

    assert _prefetch(downloader, clock) == ["python", "rust"]
    assert len(downloader.calls) == 2


def test_no_retry_starts_past_the_deadline():
    downloader = _FakeDownloader(_http_error(504))
    clock = _FakeClock()

    with pytest.raises(GrammarPrefetchError, match=r"after 2 attempts within 10s"):
        _prefetch(downloader, clock, deadline_seconds=10)

    assert len(downloader.calls) == 2
    assert clock.sleeps == [4.0]


def test_classification_strips_credentials_query_and_fragment_from_urls():
    failure = classify_download_error(
        RuntimeError(
            "Download error: Failed to download "
            "https://user:pass@example.test:8443/a/parsers.tar.zst?sig=abc#frag: http status: 504"
        )
    )
    assert failure.transient
    assert failure.url == "https://example.test:8443/a/parsers.tar.zst"
    assert failure.describe() == "HTTP 504 for https://example.test:8443/a/parsers.tar.zst"


def test_cli_reports_a_sanitized_failure(monkeypatch, tmp_path):
    from mcp_server.cli.grammar_commands import grammars

    monkeypatch.setattr(grammar_cache, "configure_cache_dir", lambda cache_dir: tmp_path)

    class _Pack:
        @staticmethod
        def prefetch(names):
            raise _http_error(404)

    monkeypatch.setattr(grammar_cache, "_pack", lambda: _Pack)
    monkeypatch.setattr(grammar_cache, "prewarm_bundle", lambda deadline: tmp_path / "bundle")

    result = CliRunner().invoke(grammars, ["prefetch", "--language", "python"])

    assert result.exit_code == 1
    assert "Grammar prefetch failed: GrammarPrefetchError: grammar download failed" in result.output
    assert "HTTP 404" in result.output
    assert "super-secret-value" not in result.output


# --- verified bundle prewarm runs before the pack prefetch (treesitter-chunker 8) ---


def _recording_cli(monkeypatch, tmp_path, prewarm):
    """Route the CLI's cache, prewarm, pack prefetch and verify through recorders."""
    events = []

    def _configure(cache_dir):
        events.append(("configure", cache_dir))
        return tmp_path

    def _prewarm(deadline):
        events.append(("prewarm", deadline))
        return prewarm()

    def _prefetch(names):
        events.append(("prefetch", tuple(names)))
        return list(names)

    def _verify(names, offline=True):
        events.append(("verify", tuple(names)))
        return grammar_cache.GrammarCheck(loaded=list(names))

    monkeypatch.setattr(grammar_cache, "configure_cache_dir", _configure)
    monkeypatch.setattr(grammar_cache, "prewarm_bundle", _prewarm)
    monkeypatch.setattr(grammar_cache, "prefetch", _prefetch)
    monkeypatch.setattr(grammar_cache, "verify", _verify)
    monkeypatch.setattr(grammar_cache, "effective_cache_dir", lambda: str(tmp_path / "libs"))
    return events


def test_cli_prewarms_the_verified_bundle_before_the_pack_prefetch(monkeypatch, tmp_path):
    from mcp_server.cli.grammar_commands import grammars

    archive = tmp_path / "bundles" / "linux-x86_64-abc.tar.zst"
    events = _recording_cli(monkeypatch, tmp_path, lambda: archive)

    result = CliRunner().invoke(
        grammars, ["prefetch", "--cache-dir", str(tmp_path), "--language", "python"]
    )

    assert result.exit_code == 0, result.output
    assert [name for name, _ in events] == ["configure", "prewarm", "prefetch", "verify"]
    assert events[1] == ("prewarm", grammar_cache.PREWARM_DEADLINE_SECONDS)
    assert f"Verified parser bundle: {archive}" in result.output


def test_cli_fails_closed_when_the_verified_prewarm_fails(monkeypatch, tmp_path):
    """A bundle that cannot be verified must not fall through to the pack's own
    unverified first-use download."""
    from mcp_server.cli.grammar_commands import grammars

    def _refuse():
        raise grammar_cache.GrammarPrewarmError("Bundle size or SHA-256 differs")

    events = _recording_cli(monkeypatch, tmp_path, _refuse)

    result = CliRunner().invoke(grammars, ["prefetch", "--language", "python"])

    assert result.exit_code == 1
    assert "Verified grammar prewarm failed: Bundle size or SHA-256 differs" in result.output
    assert [name for name, _ in events] == ["configure", "prewarm"]


def test_cli_prewarm_deadline_and_opt_out(monkeypatch, tmp_path):
    from mcp_server.cli.grammar_commands import grammars

    events = _recording_cli(monkeypatch, tmp_path, lambda: tmp_path / "bundle")
    result = CliRunner().invoke(
        grammars, ["prefetch", "--prewarm-deadline", "45", "--language", "python"]
    )
    assert result.exit_code == 0, result.output
    assert ("prewarm", 45.0) in events

    events.clear()
    result = CliRunner().invoke(grammars, ["prefetch", "--no-prewarm", "--language", "python"])
    assert result.exit_code == 0, result.output
    assert [name for name, _ in events] == ["configure", "prefetch", "verify"]

    result = CliRunner().invoke(grammars, ["prefetch", "--prewarm-deadline", "0"])
    assert result.exit_code == 2


def _fake_chunker_prewarm(monkeypatch, behaviour):
    import sys
    import types

    module = types.ModuleType("chunker.prewarm")
    module.prewarm = behaviour
    monkeypatch.setitem(sys.modules, "chunker.prewarm", module)


def test_prewarm_bundle_passes_the_deadline_and_returns_the_archive(monkeypatch, tmp_path):
    seen = {}

    def _prewarm(*, deadline):
        seen["deadline"] = deadline
        return tmp_path / "bundle.tar.zst"

    _fake_chunker_prewarm(monkeypatch, _prewarm)

    assert grammar_cache.prewarm_bundle(12.5) == tmp_path / "bundle.tar.zst"
    assert seen == {"deadline": 12.5}


@pytest.mark.parametrize(
    "raised, expected",
    [
        (
            TimeoutError("parsers-linux-x86_64.tar.zst exceeded the 5-second prewarm deadline"),
            "exceeded the 5-second prewarm deadline",
        ),
        (
            RuntimeError(
                "Could not prewarm parsers-linux-x86_64.tar.zst: Bundle size or SHA-256 "
                "differs from the pinned release"
            ),
            "differs from the pinned release",
        ),
        (ValueError("deadline must be a finite positive number of seconds"), "finite positive"),
        (OSError("disk full"), "disk full"),
    ],
)
def test_prewarm_bundle_reports_every_failure_as_one_typed_error(monkeypatch, raised, expected):
    def _prewarm(*, deadline):
        raise raised

    _fake_chunker_prewarm(monkeypatch, _prewarm)

    with pytest.raises(grammar_cache.GrammarPrewarmError, match=expected):
        grammar_cache.prewarm_bundle(5)


def _prewarm_error(detail: str) -> RuntimeError:
    """A failure worded like treesitter-chunker 8.0.0's prewarm."""
    return RuntimeError(f"Could not prewarm parsers-linux-x86_64.tar.zst: {detail}")


def _prewarm_with(monkeypatch, *outcomes, deadline_seconds=300.0):
    """Run ``prewarm_bundle`` on a fake clock; return its deadlines and sleeps."""
    clock = _FakeClock()
    pending = list(outcomes)
    deadlines: list[float] = []

    def _prewarm(*, deadline):
        deadlines.append(deadline)
        outcome = pending.pop(0) if len(pending) > 1 else pending[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    _fake_chunker_prewarm(monkeypatch, _prewarm)
    try:
        result = grammar_cache.prewarm_bundle(
            deadline_seconds, sleep=clock.sleep, clock=clock, jitter=lambda: 1.0
        )
    except grammar_cache.GrammarPrewarmError as exc:
        result = exc
    return result, deadlines, clock.sleeps


@pytest.mark.parametrize(
    "detail",
    [
        "HTTP 504 obtaining release artifact",
        "HTTP 500 obtaining release artifact",
        "HTTP 429 obtaining release artifact",
        "HTTP 408 obtaining release artifact",
        "Could not read release artifact (URLError)",
        "Could not read release artifact (ConnectionResetError)",
        "Could not read release artifact (RemoteDisconnected)",
    ],
)
def test_prewarm_retries_a_short_download_error(monkeypatch, tmp_path, caplog, detail):
    archive = tmp_path / "bundle.tar.zst"
    with caplog.at_level(logging.WARNING, logger="mcp_server.utils.grammar_cache"):
        result, deadlines, sleeps = _prewarm_with(monkeypatch, _prewarm_error(detail), archive)

    assert result == archive
    assert sleeps == [4.0]
    # The second attempt gets only what is left of the one deadline.
    assert deadlines == [300.0, 296.0]
    assert "attempt 1/5 failed" in caplog.text and detail in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        _prewarm_error("Bundle size or SHA-256 differs from the pinned release"),
        _prewarm_error("Manifest metadata differs from the pinned release"),
        _prewarm_error("HTTP 404 obtaining release artifact"),
        _prewarm_error("Could not read release artifact (PermissionError)"),
        RuntimeError("No verified language-pack bundle for linux/riscv64"),
        TimeoutError("parsers-linux-x86_64.tar.zst exceeded the 300-second prewarm deadline"),
    ],
)
def test_prewarm_tries_other_failures_once(monkeypatch, error):
    result, deadlines, sleeps = _prewarm_with(monkeypatch, error)

    assert isinstance(result, grammar_cache.GrammarPrewarmError)
    assert str(result) == str(error)
    assert deadlines == [300.0]
    assert sleeps == []


@pytest.mark.parametrize(
    "detail",
    [
        "Cache has an untrusted parent directory: /srv/shared",
        "Cache directory must be protected from other writers: /srv/shared",
    ],
)
def test_prewarm_says_what_to_do_about_a_shared_cache_folder(monkeypatch, detail):
    error = _prewarm_error(detail)

    result, deadlines, _sleeps = _prewarm_with(monkeypatch, error)

    assert deadlines == [300.0]
    assert str(result).startswith(str(error))
    assert "chmod go-w" in str(result) and "--cache-dir" in str(result)


def test_prewarm_gives_up_after_the_attempt_bound_and_within_the_deadline(monkeypatch):
    error = _prewarm_error("HTTP 504 obtaining release artifact")

    result, deadlines, sleeps = _prewarm_with(monkeypatch, error)
    assert len(deadlines) == PREFETCH_ATTEMPTS == 5
    assert sleeps == [4.0, 8.0, 16.0, 32.0]
    assert "HTTP 504" in str(result) and "attempt 5, giving up" in str(result)

    result, deadlines, sleeps = _prewarm_with(monkeypatch, error, deadline_seconds=10)
    assert deadlines == [10, 6.0]
    assert sleeps == [4.0]
    assert "attempt 2, giving up" in str(result)


def test_prewarm_bundle_strips_credentials_from_a_reported_url(monkeypatch):
    def _prewarm(*, deadline):
        raise RuntimeError(
            "Could not prewarm: https://user:super-secret-value@mirror.test/p.tar.zst?sig=abc"
        )

    _fake_chunker_prewarm(monkeypatch, _prewarm)

    with pytest.raises(grammar_cache.GrammarPrewarmError) as caught:
        grammar_cache.prewarm_bundle(5)
    assert "super-secret-value" not in str(caught.value)
    assert "sig=abc" not in str(caught.value)
    assert "https://mirror.test/p.tar.zst" in str(caught.value)


def test_real_prewarm_verifies_a_warm_cache_and_refuses_a_tampered_bundle(tmp_path):
    """Real treesitter-chunker 8 prewarm against a private copy of the warm
    cache: an intact bundle verifies with every download source unreachable, and
    a bundle whose bytes changed is refused instead of trusted."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    version_dir = Path(grammar_cache.effective_cache_dir()).parent
    bundles = sorted((version_dir / "bundles").glob("*.tar.zst"))
    if not (version_dir / "manifest.json").is_file() or not bundles:
        reason = f"no prewarmed parser bundle under {version_dir}"
        if os.environ.get("MCP_REQUIRE_GRAMMARS") == "1":
            pytest.fail(f"MCP_REQUIRE_GRAMMARS=1 forbids skipping: {reason}")
        pytest.skip(reason)
    root = tmp_path / "cache"
    private = root / "tree-sitter-language-pack" / version_dir.name
    (private / "bundles").mkdir(parents=True, mode=0o700)
    for parent in (root, private.parent, private, private / "bundles"):
        parent.chmod(0o700)
    shutil.copy2(version_dir / "manifest.json", private / "manifest.json")
    copied = private / "bundles" / bundles[0].name
    shutil.copy2(bundles[0], copied)

    script = (
        "import sys\n"
        "from mcp_server.utils import grammar_cache\n"
        "grammar_cache.configure_cache_dir(sys.argv[1])\n"
        "try:\n"
        "    print('OK', grammar_cache.prewarm_bundle(60))\n"
        "except grammar_cache.GrammarPrewarmError as exc:\n"
        "    print('REFUSED', exc)\n"
    )
    # No proxy can be reached, so any attempt to download fails fast.
    env = {
        **os.environ,
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "",
    }
    env.pop(grammar_cache.MANIFEST_URL_ENV, None)

    def _run():
        return subprocess.run(
            [sys.executable, "-c", script, str(root)],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )

    intact = _run()
    assert intact.stdout.startswith(f"OK {copied}"), intact.stdout + intact.stderr

    with copied.open("r+b") as handle:
        handle.seek(1024)
        byte = handle.read(1)
        handle.seek(1024)
        handle.write(bytes([byte[0] ^ 0xFF]))
    tampered = _run()
    assert tampered.stdout.startswith("REFUSED"), tampered.stdout + tampered.stderr
