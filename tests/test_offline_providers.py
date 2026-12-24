"""The shared defaults in conftest.py keep every test away from hosted providers."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Synthetic values, as if exported in the developer's shell.
INHERITED = {
    name: f"synthetic-{name.lower()}"
    for name in (
        "ANTHROPIC_API_KEY",
        "CEREBRAS_API_KEY",
        "COHERE_API_KEY",
        "OPENAI_API_KEY",
        "TYPESAFE_API_KEY",
        "VOYAGE_API_KEY",
    )
}

# Every dispatch below is refused before a lookup, connection or native call, and every
# refusal is swallowed, as the provider fallbacks in the product do.
_INNER = """
import asyncio
import os
import socket
import subprocess
import sys

import pytest

KEYS = [name for name in os.environ if name.endswith("_API_KEY") and "synthetic" in os.environ[name]]


def swallow(send):
    try:
        send()
    except Exception:
        pass


def test_inherited_keys_are_absent():
    listing = "import os; print([v for v in os.environ.values() if v.startswith('synthetic-')])"
    child = subprocess.run([sys.executable, "-c", listing], capture_output=True, text=True)
    assert KEYS == [] and child.stdout.strip() == "[]"


def test_flagless_live_marker_stays_offline():
    assert "VOYAGE_API_KEY" not in os.environ


test_flagless_live_marker_stays_offline = pytest.mark.live_provider(
    test_flagless_live_marker_stays_offline
)


def test_loopback_refusal_is_not_external():
    swallow(lambda: socket.create_connection(("127.0.0.1", 9), timeout=1))


def test_blocked_openai():
    import openai

    client = openai.OpenAI(api_key="synthetic", max_retries=0)
    swallow(lambda: client.embeddings.create(model="m", input="x"))


def test_blocked_voyage():
    import voyageai

    swallow(lambda: voyageai.Client(api_key="synthetic").embed(["x"], model="m"))


def test_blocked_private_endpoint():
    swallow(lambda: socket.create_connection(("ai", 8002), timeout=1))


def test_blocked_httpx_async():
    import httpx

    async def send():
        async with httpx.AsyncClient() as client:
            await client.post("https://api.anthropic.com/v1/messages")

    swallow(lambda: asyncio.run(send()))


@pytest.mark.requires_network
def test_blocked_provider_despite_network_marker():
    swallow(lambda: socket.create_connection(("api.cohere.com", 443), timeout=1))


@pytest.mark.parametrize("name", ["SummarizeFileChunks", "DecideSummaryOne", "spec", "stream"])
def test_blocked_native_baml(name, monkeypatch):
    import baml_sdk

    monkeypatch.setenv("CEREBRAS_API_KEY", "synthetic")
    monkeypatch.setenv("TYPESAFE_API_KEY", "synthetic")
    file = dict(language="python", file_path="a.py", file_content="x", chunks=[])
    if name == "DecideSummaryOne":
        client = baml_sdk.SummaryDecisionClient_sync(200)
        swallow(lambda: baml_sdk.DecideSummaryOne_sync("x", client))
    elif name == "spec":
        spec = baml_sdk.SummarizeFileChunks_spec_sync(**file)
        assert spec.build_request_sync().url.startswith("https://api.cerebras.ai/")
        swallow(spec.call_sync)
    elif name == "stream":
        swallow(lambda: baml_sdk.SummarizeFileChunks_stream_sync(**file))
    else:
        swallow(lambda: asyncio.run(baml_sdk.SummarizeFileChunks(**file)))
"""


def _run(path: Path, **extra: str) -> str:
    env = {k: v for k, v in os.environ.items() if k != "RUN_REAL_WORLD_TESTS"}
    env.update(INHERITED, **extra)
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-c", os.devnull, "-p", "tests.conftest"),
            *("-p", "no:cacheprovider", "-o", "asyncio_mode=auto", "-rA", "--tb=no", "-q"),
            *("--rootdir", str(path.parent), "--basetemp", str(path.parent / "inner")),
            str(path),
        ],
        cwd=path.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout


def test_a_swallowed_provider_dispatch_still_fails_the_test(tmp_path):
    path = tmp_path / "test_inner.py"
    path.write_text(_INNER)
    report = _run(path).splitlines()

    failed = {line.split("::")[1].split(" ")[0] for line in report if line.startswith("ERROR")}
    assert failed == {
        "test_blocked_openai",
        "test_blocked_voyage",
        "test_blocked_private_endpoint",
        "test_blocked_httpx_async",
        "test_blocked_provider_despite_network_marker",
        "test_blocked_native_baml[SummarizeFileChunks]",
        "test_blocked_native_baml[DecideSummaryOne]",
        "test_blocked_native_baml[spec]",
        "test_blocked_native_baml[stream]",
    }, report
    assert not [line for line in report if line.startswith("FAILED")]
    assert sum(line.startswith("PASSED") for line in report) == 12, report


def test_live_provider_marker_restores_inherited_keys_behind_its_flag(tmp_path):
    path = tmp_path / "test_inner.py"
    path.write_text("""
import os, pytest

@pytest.mark.live_provider
def test_live():
    assert os.environ["VOYAGE_API_KEY"] == "synthetic-voyage_api_key"

def test_unmarked():
    assert "VOYAGE_API_KEY" not in os.environ
""")
    assert "2 passed" in _run(path, RUN_REAL_WORLD_TESTS="1")
