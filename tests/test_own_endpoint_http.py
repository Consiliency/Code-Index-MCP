"""A request for the operator's own endpoint reaches only the host they configured.

Every server here is local. ``127.0.0.1`` and ``localhost`` stand for two hosts.
"""

import asyncio
import contextlib
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from types import SimpleNamespace

import pytest

from mcp_server.config.settings import ModelEndpointRefused, Settings
from mcp_server.indexing.summarization import FileBatchSummarizer
from mcp_server.setup import semantic_preflight as preflight
from mcp_server.setup.semantic_preflight import EnrichmentModelResolution
from mcp_server.utils.embedding_providers import OpenAICompatibleEmbeddingProvider
from mcp_server.utils.semantic_indexer import SemanticIndexer
from tests.test_summarization import _seed_chunk_summary_tables

pytestmark = pytest.mark.requires_network  # Bounded loopback servers only.

KEY = "synthetic-real-key"
_ANSWER = {
    "id": "x",
    "object": "list",
    "created": 1,
    "model": "m",
    "data": [{"id": "m", "index": 0, "object": "embedding", "embedding": [0.0]}],
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "Synthetic summary."},
        }
    ],
    "result": {
        "collections": [],
        "config": {"params": {"vectors": {"size": 1, "distance": "Cosine"}}},
    },
}


@pytest.fixture
def serve():
    """Start local servers which record their requests.

    Each request takes the next code, and the last one repeats. ``post`` replaces the code
    for POST requests. A redirect adds the request's path to ``location``, and ``broken``
    gives it a body that the client cannot read. ``refuse`` is a path that always redirects.
    """
    servers = []

    def start(*codes, location=None, post=None, broken=None, refuse=None):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                code = codes[min(len(seen), len(codes) - 1)] if codes else 200
                if post and self.command == "POST":
                    code = post
                if refuse and self.path == refuse:
                    code = 307
                if self.path.startswith("/moved"):
                    code = 200
                body = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
                seen.append(SimpleNamespace(target=self.path, body=body, headers=self.headers))
                data = json.dumps(_ANSWER).encode() if code == 200 else b""
                length = len(data)
                breaks = broken if code in (302, 307) else None
                if breaks:
                    data = b"not gzip"
                    length = len(data) if breaks == "gzip" else 1000
                    self.close_connection = True
                self.send_response(code)
                if code in (302, 307):
                    self.send_header("x-should-retry", "true")
                    if location:
                        self.send_header("location", location + self.path)
                self.send_header("content-type", "application/json")
                if breaks == "gzip":
                    self.send_header("content-encoding", "gzip")
                self.send_header("content-length", str(length))
                self.end_headers()
                self.wfile.write(data)
                if breaks == "reset":
                    # Let the client read the headers first. Zero linger turns a close into a reset.
                    self.connection.settimeout(0.2)
                    with contextlib.suppress(OSError):
                        self.connection.recv(1)
                    linger = struct.pack("ii", 1, 0)
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    self.connection.close()

            do_GET = do_POST = do_CONNECT = answer

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        servers.append((server, thread))
        return SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", seen=seen)

    yield start
    for server, thread in servers:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.delenv("MCP_DEPLOYMENT_PROFILE", raising=False)
    monkeypatch.setattr("urllib.request._opener", None)  # It keeps the first proxies it saw.
    monkeypatch.setattr("openai._base_client.MAX_RETRY_DELAY", 0)
    monkeypatch.setenv("OWN_KEY", KEY)
    monkeypatch.setenv("QDRANT_API_KEY", KEY)


def _writer(tmp_path, url, session=None):
    config = {"base_url": f"{url}/v1", "model_name": "m", "api_key_env": "OWN_KEY"}
    writer = FileBatchSummarizer(
        str(tmp_path / "own.db"), None, session=session, summarization_config=config if url else {}
    )
    writer._profile_model_resolution = EnrichmentModelResolution("m", "m", "configured")
    return writer


async def _summary(url, tmp_path, monkeypatch):
    text, _ = await _writer(tmp_path, url)._call_profile_api("system", "SOURCE")
    return text


async def _summary_credential(url, tmp_path, monkeypatch):
    return _writer(tmp_path, url)._profile_credential()


async def _openai_route(url, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", f"{url}/v1")
    return await _writer(tmp_path, None)._call_openai_api("system", "SOURCE")


async def _embedding(url, tmp_path, monkeypatch):
    provider = OpenAICompatibleEmbeddingProvider("m", 1, api_key=KEY, base_url=f"{url}/v1")
    try:
        return provider.embed_with_provenance(["SOURCE"]).items
    finally:
        provider.client.close()


def _checked(result):
    if not result.ok:
        assert result.details["failure_class"] == "model_endpoint_refused", result.message
        raise ModelEndpointRefused(result.message)
    return True


async def _probe(url, tmp_path, monkeypatch):
    resolution = preflight.resolve_enrichment_model(
        base_url=f"{url}/v1", configured_model="m", api_key_env="OWN_KEY", timeout_s=5
    )
    if resolution.probe_failure:
        raise ModelEndpointRefused(resolution.probe_failure)
    return resolution.models_probe_verified


async def _chat_check(url, tmp_path, monkeypatch):
    return _checked(
        preflight.check_enrichment_chat(
            base_url=f"{url}/v1", model="m", api_key_env="OWN_KEY", timeout_s=5
        )
    )


async def _embedding_check(url, tmp_path, monkeypatch):
    return _checked(
        preflight.check_embedding_smoke(
            base_url=f"{url}/v1",
            model="m",
            api_key_env="OWN_KEY",
            expected_dimension=1,
            timeout_s=5,
        )
    )


async def _models_check(url, tmp_path, monkeypatch):
    return _checked(preflight.check_openai_compatible(f"{url}/v1", timeout_s=5))


async def _qdrant_check(url, tmp_path, monkeypatch):
    return _checked(preflight.check_qdrant(url, timeout_s=5))


async def _collection_check(url, tmp_path, monkeypatch):
    return _checked(
        preflight.check_qdrant_collection(
            qdrant_url=url,
            collection_name="code",
            expected_dimension=1,
            expected_distance="cosine",
            timeout_s=5,
        )
    )


MODEL_CLIENTS = [
    pytest.param(_summary, "SEMANTIC_ENRICHMENT_BASE_URL", id="summary"),
    pytest.param(_openai_route, "OPENAI_BASE_URL", id="openai-route"),
    pytest.param(_embedding, "SEMANTIC_EMBEDDING_BASE_URL", id="embedding"),
    pytest.param(_probe, "SEMANTIC_ENRICHMENT_BASE_URL", id="model-probe"),
    pytest.param(_chat_check, "SEMANTIC_ENRICHMENT_BASE_URL", id="chat-check"),
    pytest.param(_embedding_check, "SEMANTIC_EMBEDDING_BASE_URL", id="embedding-check"),
    pytest.param(_models_check, "SEMANTIC_EMBEDDING_BASE_URL", id="models-check"),
]
QDRANT_CLIENTS = [
    pytest.param(_qdrant_check, "QDRANT_URL", id="qdrant-check"),
    pytest.param(_collection_check, "QDRANT_URL", id="collection-check"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [302, 307])
@pytest.mark.parametrize(("send", "setting"), MODEL_CLIENTS + QDRANT_CLIENTS)
async def test_redirect_to_another_host_is_refused(
    serve, tmp_path, monkeypatch, send, setting, code
):
    other = serve()
    elsewhere = other.url.replace("127.0.0.1", "localhost")
    own = serve(code, location=elsewhere)

    with pytest.raises(ModelEndpointRefused) as refused:
        await send(own.url, tmp_path, monkeypatch)

    assert own.seen and other.seen == []
    message = str(refused.value)
    assert message.startswith(f"Set {setting} to ")
    assert "127.0.0.1 redirected a request to localhost" in message
    assert KEY not in message and len(message) < 300


@pytest.mark.asyncio
@pytest.mark.parametrize(("send", "setting"), MODEL_CLIENTS + QDRANT_CLIENTS)
async def test_a_redirect_is_reported_without_a_misread_host(
    serve, tmp_path, monkeypatch, send, setting
):
    """With an unescaped "/" in the credentials, what looks like the host is a part of them."""
    own = serve(307, location=serve().url.replace("127.0.0.1", "localhost"))
    with pytest.raises(ModelEndpointRefused) as refused:
        await send(f"{own.url}/rest@model-server", tmp_path, monkeypatch)
    message = str(refused.value)
    assert "the configured host redirected a request to localhost" in message
    assert "127.0.0.1" not in message and "rest" not in message


PROFILE_CLIENTS = pytest.mark.parametrize(
    ("send", "json_name"),
    [
        (_summary, "enrichment_api_base"),
        (_probe, "enrichment_api_base"),
        (_chat_check, "enrichment_api_base"),
        (_embedding, "openai_api_base"),
        (_embedding_check, "the embedding address"),
        (_models_check, "the embedding address"),
    ],
)


@pytest.mark.asyncio
@PROFILE_CLIENTS
async def test_refusal_names_the_profile_json_that_sets_the_address(
    serve, tmp_path, monkeypatch, send, json_name
):
    """The address variables have no effect on a profile from ``SEMANTIC_PROFILES_JSON``."""
    monkeypatch.setenv("SEMANTIC_PROFILES_JSON", "{}")
    own = serve(307, location="http://localhost:9")
    with pytest.raises(ModelEndpointRefused) as refused:
        await send(own.url, tmp_path, monkeypatch)
    expected = f"Set {json_name} in SEMANTIC_PROFILES_JSON to the final address"
    assert str(refused.value).startswith(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("profiles", ["{}", None])
@pytest.mark.parametrize(
    ("send", "json_name", "variable"),
    [
        (_summary_credential, "enrichment_api_base", "SEMANTIC_ENRICHMENT_BASE_URL"),
        (_embedding, "openai_api_base", "SEMANTIC_EMBEDDING_BASE_URL"),
        (_embedding_check, "the embedding address", "SEMANTIC_EMBEDDING_BASE_URL"),
    ],
)
async def test_forbidden_address_names_the_setting_that_supplies_it(
    tmp_path, monkeypatch, send, json_name, variable, profiles
):
    monkeypatch.setenv("MCP_DEPLOYMENT_PROFILE", "fleet_local")
    if profiles:
        monkeypatch.setenv("SEMANTIC_PROFILES_JSON", profiles)
        variable = f"{json_name} in SEMANTIC_PROFILES_JSON"
    with pytest.raises(ModelEndpointRefused) as refused:
        await send("https://api.openai.com", tmp_path, monkeypatch)
    assert str(refused.value).startswith(f"Set {variable} to your own server")


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_summary, _embedding, _chat_check, _qdrant_check])
async def test_refusal_never_repeats_credentials_from_the_redirect(
    serve, tmp_path, monkeypatch, send
):
    other = serve()
    own = serve(307, location=other.url.replace("127.0.0.1", "user:hidden-password@localhost"))
    with pytest.raises(ModelEndpointRefused, match="to localhost, ") as refused:
        await send(own.url, tmp_path, monkeypatch)
    assert other.seen == []
    assert "user" not in str(refused.value) and "hidden" not in str(refused.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_summary, _embedding, _probe, _models_check, _qdrant_check])
async def test_redirect_on_the_same_host_is_followed(serve, tmp_path, monkeypatch, send):
    own = serve(307, location="/moved")
    assert await send(own.url, tmp_path, monkeypatch)
    assert [r.target.startswith("/moved") for r in own.seen] == [False, True]


def _use_proxy(monkeypatch, proxy):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy.url)
        monkeypatch.setenv(name.lower(), proxy.url)


@pytest.mark.asyncio
@pytest.mark.parametrize(("send", "setting"), MODEL_CLIENTS)
async def test_own_endpoint_is_reached_without_the_proxy(
    serve, tmp_path, monkeypatch, send, setting
):
    own, proxy = serve(), serve()
    _use_proxy(monkeypatch, proxy)
    assert await send(own.url, tmp_path, monkeypatch)
    assert own.seen and proxy.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_summary, _openai_route, _embedding, _probe])
async def test_hosted_endpoint_keeps_the_proxy(serve, tmp_path, monkeypatch, send):
    proxy = serve()
    _use_proxy(monkeypatch, proxy)
    assert await send("http://api.openai.com", tmp_path, monkeypatch)
    assert proxy.seen and all(r.target.startswith("http://api.openai.com/") for r in proxy.seen)


def test_own_endpoint_uses_the_http_library_of_the_sdk():
    """openai 3 moved from httpx to httpx2, and a transport of the other one fails."""
    from openai import DEFAULT_CONNECTION_LIMITS

    from mcp_server.config.model_http import openai_client_options

    library = import_module(type(DEFAULT_CONNECTION_LIMITS).__module__.partition(".")[0])
    for asynchronous in (False, True):
        options = openai_client_options(
            "http://127.0.0.1:9/v1", "SETTING", asynchronous=asynchronous
        )
        client = options["http_client"]
        assert isinstance(client, (library.Client, library.AsyncClient))
        assert isinstance(client._transport, (library.HTTPTransport, library.AsyncHTTPTransport))


@pytest.mark.asyncio
async def test_own_endpoint_still_honors_ssl_cert_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    for send in (_summary, _embedding):
        with pytest.raises(FileNotFoundError):
            await send("https://127.0.0.1:9", tmp_path, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_summary, _openai_route, _embedding])
@pytest.mark.parametrize(
    ("codes", "requests"),
    [((307, 400), 1), ((307, 429), 1), ((307, 500), 1), ((500, 307, 500), 2)],
)
async def test_refused_redirect_is_not_retried(serve, tmp_path, monkeypatch, send, codes, requests):
    """A retry could fail in another way, and that failure would hide the refusal."""
    other = serve()
    own = serve(*codes, location=other.url.replace("127.0.0.1", "localhost"))
    with pytest.raises(ModelEndpointRefused, match="redirected a request to localhost"):
        await send(own.url, tmp_path, monkeypatch)
    assert len(own.seen) == requests and other.seen == []


BROKEN = pytest.mark.parametrize("broken", ["short", "reset", "gzip"])


@pytest.mark.asyncio
@BROKEN
@pytest.mark.parametrize(("send", "setting"), MODEL_CLIENTS + QDRANT_CLIENTS)
async def test_refusal_does_not_depend_on_the_body_of_the_redirect(
    serve, tmp_path, monkeypatch, send, setting, broken
):
    other = serve()
    own = serve(307, location=other.url.replace("127.0.0.1", "localhost"), broken=broken)
    with pytest.raises(ModelEndpointRefused, match="redirected a request to localhost") as refused:
        await send(own.url, tmp_path, monkeypatch)
    assert str(refused.value).startswith(f"Set {setting} to ")
    paths = [r.target for r in own.seen]
    assert len(paths) == len(set(paths)) and other.seen == []


@pytest.mark.asyncio
@BROKEN
@pytest.mark.parametrize("retry", [200, 500])
@pytest.mark.parametrize("send", [_summary, _openai_route, _embedding])
async def test_refused_redirect_with_a_broken_body_is_not_retried(
    serve, tmp_path, monkeypatch, send, retry, broken
):
    other = serve()
    own = serve(307, retry, location=other.url.replace("127.0.0.1", "localhost"), broken=broken)
    with pytest.raises(ModelEndpointRefused, match="redirected a request to localhost"):
        await send(own.url, tmp_path, monkeypatch)
    assert len(own.seen) == 1 and other.seen == []


@pytest.mark.asyncio
async def test_refusal_belongs_to_one_request_on_a_shared_client(serve):
    """Neither a request at the same time nor a later one sees the refusal of another."""
    from openai import APIStatusError, AsyncOpenAI

    from mcp_server.config.model_http import openai_client_options, refused_redirect

    # Redirects only /refused; the same server answers the other paths.
    own = serve(200, location="http://localhost:9", broken="short", refuse="/v1/refused")
    options = openai_client_options(own.url, "SETTING", asynchronous=True)

    async with AsyncOpenAI(api_key=KEY, base_url=f"{own.url}/v1", **options) as client:

        async def ask(path):
            try:
                return await client.post(path, cast_to=object, body={})
            except APIStatusError as exc:
                return refused_redirect(exc)

        paths = ["/refused", "/ok"] * 2
        answers = await asyncio.gather(*map(ask, paths)) + [await ask("/ok")]

    for path, answer in zip(paths + ["/ok"], answers):
        assert isinstance(answer, ModelEndpointRefused) == (path == "/refused"), path
    assert len(own.seen) == len(paths) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        None,
        "http://[localhost",
        "http://localhost:1\\@127.0.0.1",
        "http://127.0.0.1:99999",
        "ftp://127.0.0.1",
    ],
)
@pytest.mark.parametrize(("send", "setting"), MODEL_CLIENTS + QDRANT_CLIENTS)
async def test_redirect_without_a_readable_address_is_refused(
    serve, tmp_path, monkeypatch, send, setting, location
):
    own = serve(302, location=location)
    with pytest.raises(ModelEndpointRefused, match="to a missing or unreadable address") as refused:
        await send(own.url, tmp_path, monkeypatch)
    assert str(refused.value).startswith(f"Set {setting} to ")


@pytest.fixture
def other_provider(serve, monkeypatch):
    """Turn on one other provider. Return its client session and what it received."""
    import httpx

    sent = []
    openai = serve()

    @contextlib.asynccontextmanager
    async def client(_key):
        yield None

    async def baml(**kwargs):
        sent.append("cerebras")
        chunks = kwargs.get("chunks") or []
        summaries = [SimpleNamespace(chunk_id=c.chunk_id, summary="Other.") for c in chunks]
        return SimpleNamespace(summary="Other.", summaries=summaries)

    async def post(_client, url, **kwargs):
        sent.append("anthropic")
        body = {"content": [{"text": "Other."}]}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    async def sample(**kwargs):
        sent.append("sampling")
        return SimpleNamespace(content=SimpleNamespace(text="Other."), model="m")

    monkeypatch.setattr("mcp_server.indexing.summarization._cerebras_client", client)
    monkeypatch.setattr("baml_sdk.SummarizeChunkAlone", baml)
    monkeypatch.setattr("baml_sdk.SummarizeFileChunks", baml)
    monkeypatch.setattr("httpx.AsyncClient.post", post)

    def turn_on(name):
        session = None
        if name == "sampling":
            session = SimpleNamespace(
                client_params=SimpleNamespace(
                    capabilities=SimpleNamespace(sampling=SimpleNamespace())
                ),
                create_message=sample,
            )
        else:
            monkeypatch.setenv(f"{name}_API_KEY", KEY)
            monkeypatch.setenv("OPENAI_BASE_URL", f"{openai.url}/v1")
        return session, lambda: sent + ["openai" for _ in openai.seen]

    return turn_on


async def _file_path(writer, tmp_path):
    store, file_id = _seed_chunk_summary_tables(tmp_path / "own.db", tmp_path)
    store.close()
    chunks = [
        {"chunk_id": f"c{i}", "content": "SOURCE", "line_start": i, "line_end": i} for i in (1, 2)
    ]
    result = await writer.summarize_file_chunks(file_id, "a.py", "SOURCE", chunks, persist=False)
    return [s.summary for s in result.summaries]


async def _single_chunk_path(writer, tmp_path):
    store, file_id = _seed_chunk_summary_tables(tmp_path / "own.db", tmp_path)
    store.close()
    text = await writer.summarize_chunk(
        chunk_hash="single",
        file_id=file_id,
        chunk_start=1,
        chunk_end=1,
        symbol="s",
        content="SOURCE",
        language="python",
        is_authoritative=False,
    )
    return [text] if text else []


PATHS = pytest.mark.parametrize("summarize", [_file_path, _single_chunk_path])


@pytest.mark.asyncio
@PATHS
@pytest.mark.parametrize("codes", [(307,), (307, 429), (307, 500)])
@pytest.mark.parametrize(
    ("route", "other"),
    [
        ("profile", "ANTHROPIC"),
        ("profile", "OPENAI"),
        ("profile", "CEREBRAS"),
        ("profile", "sampling"),
        # The first direct provider with a key is the only one used, so sampling comes next.
        ("openai", "sampling"),
    ],
)
async def test_refused_redirect_never_picks_another_provider(
    serve, tmp_path, monkeypatch, caplog, other_provider, route, other, codes, summarize
):
    elsewhere = serve()
    own = serve(*codes, location=elsewhere.url.replace("127.0.0.1", "localhost"))
    session, sent = other_provider(other)
    if route == "openai":
        monkeypatch.setenv("OPENAI_API_KEY", KEY)
        monkeypatch.setenv("OPENAI_BASE_URL", f"{own.url}/v1")
    writer = _writer(tmp_path, own.url if route == "profile" else None, session)

    assert await summarize(writer, tmp_path) == []

    assert (sent(), elsewhere.seen) == ([], [])
    assert len(own.seen) == 1, "The own server is asked once, not once per chunk"
    setting = "SEMANTIC_ENRICHMENT_BASE_URL" if route == "profile" else "OPENAI_BASE_URL"
    assert caplog.text.count(f"Set {setting} to the final address") == 1


@pytest.mark.asyncio
@PATHS
@BROKEN
@pytest.mark.parametrize("codes", [(307,), (307, 500)])
@pytest.mark.parametrize(("route", "other"), [("profile", "ANTHROPIC"), ("openai", "sampling")])
async def test_refused_redirect_with_a_broken_body_never_picks_another_provider(
    serve, tmp_path, monkeypatch, caplog, other_provider, route, other, codes, broken, summarize
):
    elsewhere = serve()
    location = elsewhere.url.replace("127.0.0.1", "localhost")
    own = serve(*codes, location=location, broken=broken)
    session, sent = other_provider(other)
    if route == "openai":
        monkeypatch.setenv("OPENAI_API_KEY", KEY)
        monkeypatch.setenv("OPENAI_BASE_URL", f"{own.url}/v1")
    writer = _writer(tmp_path, own.url if route == "profile" else None, session)

    assert await summarize(writer, tmp_path) == []

    assert (sent(), elsewhere.seen, len(own.seen)) == ([], [], 1)
    setting = "SEMANTIC_ENRICHMENT_BASE_URL" if route == "profile" else "OPENAI_BASE_URL"
    assert caplog.text.count(f"Set {setting} to the final address") == 1


@pytest.mark.asyncio
@PATHS
@pytest.mark.parametrize("other", ["OPENAI", "sampling"])
@pytest.mark.parametrize("code", [401, 500])
async def test_redirected_model_probe_never_picks_another_provider(
    serve, tmp_path, caplog, other_provider, summarize, other, code
):
    """The summary request really fails, but the server already tried to send us elsewhere."""
    elsewhere = serve()
    own = serve(302, location=elsewhere.url.replace("127.0.0.1", "localhost"), post=code)
    session, sent = other_provider(other)
    writer = _writer(tmp_path, own.url, session)
    writer._profile_model_resolution = None

    # The model is resolved once, and the second call must still remember its refusal.
    for _ in range(2):
        assert await summarize(writer, tmp_path) == []
    assert any(r.body for r in own.seen) and (sent(), elsewhere.seen) == ([], [])
    assert caplog.text.count("Set SEMANTIC_ENRICHMENT_BASE_URL to the final address") == 1


@pytest.mark.asyncio
@PATHS
async def test_own_server_may_redirect_only_its_model_list(serve, tmp_path, summarize):
    own = serve(302, location="http://localhost:9", post=200)
    writer = _writer(tmp_path, own.url)
    writer._profile_model_resolution = None
    assert set(await summarize(writer, tmp_path)) == {"Synthetic summary."}


@pytest.mark.asyncio
@PATHS
async def test_own_server_that_really_fails_still_falls_back(
    serve, tmp_path, other_provider, summarize
):
    own = serve(500)
    session, sent = other_provider("ANTHROPIC")
    assert await summarize(_writer(tmp_path, own.url, session), tmp_path)
    assert set(sent()) == {"anthropic"}


@pytest.mark.parametrize("source", ["yaml", "json"])
@pytest.mark.asyncio
async def test_summary_refusal_leaves_out_a_name_that_is_no_variable(
    tmp_path, monkeypatch, caplog, source
):
    """The configured name belongs in the text only if it names a key's variable."""
    pasted = "sk-proj-Synthetic0123456789"
    url = "https://api.openai.com/v1"
    for name in ("SEMANTIC_PROFILES_JSON", "SEMANTIC_ENRICHMENT_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("VLLM_SUMMARIZATION_BASE_URL", raising=False)

    def writer(api_key_env):
        if source == "json":
            enrichment = {"enrichment_api_base": url, "enrichment_api_key_env": api_key_env}
            profiles = {"own": {"build_metadata": enrichment}}
            monkeypatch.setenv("SEMANTIC_PROFILES_JSON", json.dumps(profiles))
        else:
            summary = {"base_url": url, "api_key_env": api_key_env, "model_name": "m"}
            path = tmp_path / "profiles.yaml"
            path.write_text(json.dumps({"profiles": {"own": {"summarization": summary}}}))
            monkeypatch.setenv("MCP_PROFILES_PATH", str(path))
        config = Settings.from_environment().get_profile_summarization_config("own")
        assert (config["base_url"], config["api_key_env"]) == (url, api_key_env)
        made = FileBatchSummarizer(str(tmp_path / "own.db"), None, summarization_config=config)
        made._profile_model_resolution = EnrichmentModelResolution("m", "m", "configured")
        return made

    refused = writer(pasted)
    with pytest.raises(ModelEndpointRefused) as raised:
        await refused._call_profile_api("system", "SOURCE")
    texts = [refused.profile_refusal(), refused.refusal(), str(raised.value)]
    assert "Profile summarization is off." in caplog.text
    for text in [*texts, caplog.text]:
        assert "Set the profile's api_key_env to the name of a key variable" in text
        assert pasted not in text and "Synthetic" not in text
    assert all(pasted not in repr(vars(record)) for record in caplog.records)
    # The name of a variable is still the most useful thing to say.
    assert "Set OPENAI_API_KEY to a real key" in writer("OPENAI_API_KEY").refusal()


@pytest.mark.parametrize("provenance", [True, False])
def test_search_reports_why_the_query_was_not_embedded(monkeypatch, provenance):
    refusal = ModelEndpointRefused("Set SEMANTIC_EMBEDDING_BASE_URL to the final address.")

    def refuse(*args, **kwargs):
        raise refusal

    indexer = object.__new__(SemanticIndexer)
    indexer.embedding_client = SimpleNamespace(embed_with_provenance=refuse)
    monkeypatch.setattr(indexer, "_provider_supports_provenance", lambda: provenance)
    monkeypatch.setattr(indexer, "_embed_texts", refuse)
    with pytest.raises(ModelEndpointRefused) as raised:
        indexer._live_query_candidates("SOURCE", 1, None)
    assert raised.value is refusal


@pytest.mark.parametrize("key", [None, " "])
@pytest.mark.asyncio
async def test_preflight_needs_no_key_where_the_indexer_needs_none(
    serve, tmp_path, monkeypatch, key
):
    """Preflight used to report a missing key and so kept semantic search off."""
    for name in ("OWN_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
        if key is not None:
            monkeypatch.setenv(name, key)
    server = serve()
    url = f"{server.url}/v1"
    chat = preflight.check_enrichment_chat(
        base_url=url, model="m", api_key_env="OWN_KEY", timeout_s=5
    )
    vector = preflight.check_embedding_smoke(
        base_url=url, model="m", api_key_env="OWN_KEY", expected_dimension=1, timeout_s=5
    )
    assert (chat.ok, vector.ok) == (True, True), (chat.message, vector.message)
    assert not chat.details["api_key_present"] and not vector.details["api_key_present"]
    # The summary writer and the indexer send the same placeholder.
    assert await _summary(server.url, tmp_path, monkeypatch) == "Synthetic summary."
    provider = OpenAICompatibleEmbeddingProvider("m", 1, api_key=None, base_url=url)
    try:
        provider.embed_with_provenance(["SOURCE"])
    finally:
        provider.client.close()
    posts = [seen for seen in server.seen if seen.target != "/v1/models"]
    assert [seen.headers["authorization"] for seen in posts] == ["Bearer vllm-local"] * 4
