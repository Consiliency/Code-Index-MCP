"""The shared defaults in conftest.py keep every test away from hosted providers."""

import os
import subprocess
import sys
from pathlib import Path

from tests.conftest import _BAML_OFFLINE, _PROVIDER_ENV

ROOT = Path(__file__).resolve().parents[1]
#: Synthetic values, as if exported in the developer's shell.
INHERITED = {name: f"synthetic-{name.lower()}" for name in _PROVIDER_ENV}

# Every dispatch below is refused before a lookup, connection or native call, and every
# refusal is swallowed, as the provider fallbacks in the product do.
_INNER = """
import asyncio
import os
import socket
import subprocess
import sys

import pytest

KEYS = [name for name in os.environ if "_API_KEY" in name and "synthetic" in os.environ[name]]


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


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_blocked_address_without_a_lookup(method):
    with socket.socket() as sock:
        swallow(lambda: getattr(sock, method)(("192.0.2.1", 9)))


def test_blocked_httpx_async():
    import httpx

    async def send():
        async with httpx.AsyncClient() as client:
            await client.post("https://api.anthropic.com/v1/messages")

    swallow(lambda: asyncio.run(send()))


def test_blocked_native_function_handle():
    import baml_sdk  # Starts the runtime, which hands out call ids.
    from baml_bridge.proto import BamlClosure, baml_type_pb2

    class Handle:
        def _key_for_call(self):
            return 1

    closure = BamlClosure(Handle(), baml_type_pb2.BamlTyFunction())
    swallow(closure.call_sync)


@pytest.mark.requires_network
def test_ipv6_loopback_is_not_a_provider():
    swallow(lambda: socket.getaddrinfo("::1", 9))


@pytest.mark.requires_network
def test_blocked_provider_despite_network_marker():
    swallow(lambda: socket.create_connection(("api.cohere.com", 443), timeout=1))


@pytest.mark.parametrize("name", ["SummarizeFileChunks", "DecideSummaryOne", "spec", "stream", "from_spec", "shell"])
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
    elif name == "from_spec":
        from baml_sdk.ai.stream import from_spec_sync

        swallow(lambda: from_spec_sync(baml_sdk.SummarizeFileChunks_spec_sync(**file)))
    elif name == "shell":
        from baml_sdk.baml.sys import shell_sync

        swallow(lambda: shell_sync("true"))
    else:
        swallow(lambda: asyncio.run(baml_sdk.SummarizeFileChunks(**file)))
"""


#: The caller's own options must not change what the inner run collects or how it runs.
_RUN_OPTIONS = ("PYTEST_ADDOPTS", "RUN_REAL_WORLD_TESTS")


def _run(path: Path, code: int = 0, **extra: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in _RUN_OPTIONS}
    env.update(INHERITED, **extra)
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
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
    )
    assert result.returncode == code, result.stdout + result.stderr
    return result.stdout


def test_a_swallowed_provider_dispatch_still_fails_the_test(tmp_path):
    path = tmp_path / "test_inner.py"
    path.write_text(_INNER)
    report = _run(path, code=1).splitlines()

    failed = {line.split("::")[1].split(" ")[0] for line in report if line.startswith("ERROR")}
    assert failed == {
        "test_blocked_openai",
        "test_blocked_voyage",
        "test_blocked_private_endpoint",
        "test_blocked_address_without_a_lookup[connect]",
        "test_blocked_address_without_a_lookup[connect_ex]",
        "test_blocked_httpx_async",
        "test_blocked_native_function_handle",
        "test_blocked_provider_despite_network_marker",
        "test_blocked_native_baml[SummarizeFileChunks]",
        "test_blocked_native_baml[DecideSummaryOne]",
        "test_blocked_native_baml[spec]",
        "test_blocked_native_baml[stream]",
        "test_blocked_native_baml[from_spec]",
        "test_blocked_native_baml[shell]",
    }, report
    assert not [line for line in report if line.startswith("FAILED")]
    assert sum(line.startswith("PASSED") for line in report) == 18, report


def test_baml_guard_refuses_every_name_it_does_not_list():
    """Allowing by shape is not enough: none of these looks like a send."""
    for name in (
        "reflect.call_any",
        "google.internal.gcp_access_token",
        "google.internal._gm_open_sse",
        "baml.sys.run",
        "baml.http.fetch",
        "ai.FunctionSpec.unknown",
        "unknown.new",
        "",
    ):
        assert not _BAML_OFFLINE.fullmatch(name), name


def test_inherited_telemetry_is_off_in_every_test(tmp_path):
    """The bridge uploads recordings natively when a login is saved, unseen by the guards."""
    path = tmp_path / "test_inner.py"
    path.write_text("""
import os

def test_off():
    assert os.environ["MCP_BAML_TELEMETRY"] == "off"
    assert "BOUNDARY_API_KEY" not in os.environ
""")
    assert "1 passed" in _run(path, MCP_BAML_TELEMETRY="medium", BOUNDARY_API_KEY="local")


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
