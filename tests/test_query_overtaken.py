"""A read-only query whose index or HEAD changes while it runs is answered once more."""

import asyncio
import json
import os
import shutil
import threading
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from mcp_server import ClientSearchOptions, gateway, open_client
from mcp_server.cli.tool_handlers import handle_search_code
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head

SEED = {"old.py": "def shared_token():\n    return 1\n"} | {
    f"pad{number}.py": f"pad_{number} = {number}\n" for number in range(8)
}


@pytest.fixture(params=["stdio", "python", "http"])
def live(request, tmp_path, monkeypatch):
    """One repository with a published index, asked through one of the three surfaces."""
    path, repo_id = build_temp_repo(tmp_path, "overtaken", seed_files=SEED)
    with (
        boot_test_server(tmp_path, [path], seed_indexes=False) as server,
        open_client(workspace_root=path, registry_path=server.registry.registry_path) as client,
    ):
        manager = GitAwareIndexManager(
            server.registry, server.dispatcher, server.repo_resolver, server.store_registry
        )
        assert manager.sync_repository_index(repo_id).action == "full_index"
        monkeypatch.setattr(gateway, "repo_resolver", server.repo_resolver)
        monkeypatch.setattr(gateway, "dispatcher", server.dispatcher)
        monkeypatch.setattr(gateway, "query_cache", None)
        for metrics in ("metrics_collector", "business_metrics"):
            monkeypatch.setattr(gateway, metrics, MagicMock())
        yield SimpleNamespace(
            surface=request.param,
            path=path,
            repo_id=repo_id,
            server=server,
            manager=manager,
            client=client,
            dispatcher=(client if request.param == "python" else server).dispatcher,
        )
        client.dispatcher.shutdown()


def _commit(live):
    """Commit one more file that also has the token; return the new HEAD."""
    name = f"new{len(list(live.path.glob('new*.py')))}.py"
    (live.path / name).write_text("def shared_token():\n    return 2\n")
    git(live.path, "add", name)
    git(live.path, "commit", "-m", name)
    return git_head(live.path)


def _publish(live):
    _commit(live)
    assert live.manager.sync_repository_index(live.repo_id).action == "incremental_update"


def _ask(live, tool, **options):
    """Return (names of the files found, the refusal or None)."""
    if live.surface == "python":
        if tool == "search_code":
            answer = live.client.search_code(ClientSearchOptions(query="shared_token", **options))
            files = [match.file for match in answer.results]
        else:
            answer = live.client.symbol_lookup("shared_token")
            files = [answer.defined_in] if answer.found else []
        refusal = asdict(answer.index_unavailable) if answer.index_unavailable else None
    elif live.surface == "stdio":
        key = "query" if tool == "search_code" else "symbol"
        answer = live.server.call_tool(tool, {"repository": str(live.path), key: "shared_token"})
        rows = answer if isinstance(answer, list) else answer.get("results") or [answer]
        files = [row.get("file") or row.get("defined_in") for row in rows]
        refusal = answer if "error" in answer else None
    else:
        query = urlencode({"repository": str(live.path)}).encode()
        request = Request({"type": "http", "headers": [], "query_string": query})
        route = gateway.search if tool == "search_code" else gateway.symbol
        try:
            answer = asyncio.run(route(request, "shared_token", **options))
            rows = answer if isinstance(answer, list) else [answer]
            files = [row.get("file") or row.get("defined_in") for row in rows]
            refusal = None
        except HTTPException as error:
            assert error.status_code == 503
            files, refusal = [], error.detail
    return sorted({Path(file).name for file in files if file}), refusal


def _overtake(live, monkeypatch, tool, *changes):
    """Make the nth change once the nth query has read its index; return the indexes read."""
    method = "search" if tool == "search_code" else "lookup"
    original = getattr(live.dispatcher, method)
    left, read = list(changes), []

    def query(ctx, *args, **kwargs):
        answer = original(ctx, *args, **kwargs)
        answer = list(answer) if method == "search" else answer
        read.append(ctx.registry_entry.index_generation)
        if left:
            left.pop(0)(live)
        return answer

    monkeypatch.setattr(live.dispatcher, method, query)
    return read


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_a_publish_during_the_query_is_answered_from_the_new_index(live, monkeypatch, tool):
    before = live.server.registry.get(live.repo_id).index_generation
    read = _overtake(live, monkeypatch, tool, _publish)

    files, refusal = _ask(live, tool)

    assert refusal is None
    # Only the new index has both files.
    assert files == (["new0.py", "old.py"] if tool == "search_code" else files[:1])
    assert read == [before, live.server.registry.get(live.repo_id).index_generation]


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_a_commit_during_the_query_is_refused_with_the_real_state(live, monkeypatch, tool):
    read = _overtake(live, monkeypatch, tool, _commit)

    files, refusal = _ask(live, tool)

    assert not files and refusal["safe_fallback"] == "native_search"
    readiness = refusal["readiness"]
    assert (readiness["state"], readiness["ready"]) == ("stale_commit", False)
    assert readiness["current_commit"] == git_head(live.path) != readiness["last_indexed_commit"]
    # The second admission refused, so the index was not read again.
    assert len(read) == 1


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_a_query_is_repeated_only_once(live, monkeypatch, tool):
    read = _overtake(live, monkeypatch, tool, _publish, _publish, _publish)

    files, refusal = _ask(live, tool)

    assert not files and len(read) == 2
    assert (refusal["code"], refusal["safe_fallback"]) == ("index_unavailable", "native_search")
    # The answer still names the state, which is the one after the second publish.
    current = live.server.registry.get(live.repo_id)
    assert refusal["readiness"]["state"] == "ready"
    assert refusal["readiness"]["last_indexed_commit"] == current.last_indexed_commit


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_an_index_published_before_it_was_opened_is_opened_anew(live, monkeypatch, tool):
    read = _overtake(live, monkeypatch, tool)
    resolver = (live.client if live.surface == "python" else live.server).repo_resolver
    resolve = resolver.resolve_ready
    left = [_publish]

    def publish_first(selector):
        if left:
            left.pop()(live)
            return None  # What the resolver returns when the index changed under it.
        return resolve(selector)

    monkeypatch.setattr(resolver, "resolve_ready", publish_first)
    files, refusal = _ask(live, tool)
    assert refusal is None and files and len(read) == 1


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_an_undisturbed_query_and_an_ordinary_refusal_run_once(live, monkeypatch, tool):
    read = _overtake(live, monkeypatch, tool)
    assert _ask(live, tool)[1] is None and len(read) == 1

    _commit(live)
    classify = type(live.server.repo_resolver).classify
    seen = []

    def counted(self, selector):
        seen.append(selector)
        return classify(self, selector)

    monkeypatch.setattr(type(live.server.repo_resolver), "classify", counted)
    _files, refusal = _ask(live, tool)
    assert refusal["readiness"]["state"] == "stale_commit"
    assert len(read) == 1
    # As before: the shared search looks twice, and stdio once more for the allowed roots.
    looks = {("python", "search_code"): 2, ("python", "symbol_lookup"): 2}
    looks["stdio", "search_code"] = 3
    assert len(seen) == looks.get((live.surface, tool), 1)


def _add_ranking_model(live, monkeypatch):
    """Give the search a ranking model; return the queries it is asked."""
    ranked = []

    class Ranker:
        def rerank(self, query, candidates, top_k):
            ranked.append(query)
            return candidates[:top_k]

    monkeypatch.setattr(live.dispatcher, "_reranker", Ranker())
    # A plain symbol name does not reach the ranking model.
    monkeypatch.setattr(live.dispatcher, "_symbol_route", lambda *args, **kwargs: [])
    return ranked


def test_a_query_that_called_a_ranking_model_is_not_repeated(live, monkeypatch):
    ranked = _add_ranking_model(live, monkeypatch)
    read = _overtake(live, monkeypatch, "search_code", _publish)

    files, refusal = _ask(live, "search_code")

    assert not files and len(read) == len(ranked) == 1
    assert refusal["code"] == "index_unavailable"
    assert refusal["readiness"]["state"] == "ready"


@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
def test_an_index_file_replaced_from_outside_is_refused_with_its_state(live, monkeypatch, tool):
    def replace_file(live):
        database = live.server.registry.get(live.repo_id).index_path
        shutil.copy(database, f"{database}.copy")
        os.replace(f"{database}.copy", database)

    read = _overtake(live, monkeypatch, tool, replace_file)
    for _query in range(2):
        files, refusal = _ask(live, tool)
        assert not files and refusal["readiness"]["state"] == "missing_provenance"
    assert len(read) == 1


@pytest.mark.parametrize("live", ["stdio"], indirect=True)
@pytest.mark.parametrize("error", [RuntimeError("defect"), KeyError("defect")])
def test_a_defect_while_opening_an_index_is_not_a_refusal(live, monkeypatch, error):
    monkeypatch.setattr(live.server.store_registry, "get", MagicMock(side_effect=error))
    with pytest.raises(type(error), match="defect"):
        live.server.repo_resolver.resolve_ready(live.path)


@pytest.mark.parametrize("live", ["stdio"], indirect=True)
@pytest.mark.parametrize("cancel", [True, False])
def test_a_cancelled_search_is_not_repeated(live, monkeypatch, cancel):
    reading, resume = threading.Event(), threading.Event()

    def hold(live):
        _publish(live)
        reading.set()
        assert resume.wait(10)

    read = _overtake(live, monkeypatch, "search_code", hold)

    async def ask():
        query = asyncio.create_task(
            handle_search_code(
                arguments={"query": "shared_token", "repository": str(live.path)},
                dispatcher=live.dispatcher,
                repo_resolver=live.server.repo_resolver,
            )
        )
        assert await asyncio.to_thread(reading.wait, 10)
        if cancel:
            query.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait([query])
        assert query.cancelled() == cancel

    asyncio.run(ask())  # This also waits for the thread of the search.
    assert len(read) == (1 if cancel else 2)


@pytest.mark.parametrize("live", ["python"], indirect=True)
def test_the_python_client_names_one_remedy(live, monkeypatch):
    _add_ranking_model(live, monkeypatch)
    _overtake(live, monkeypatch, "search_code", _commit)

    answer = live.client.search_code(ClientSearchOptions(query="shared_token"))

    assert answer.readiness["state"] == "stale_commit" and answer.readiness["remediation"]
    assert answer.remediation == answer.readiness["remediation"]
    assert answer.remediation == answer.index_unavailable.remediation


@pytest.mark.parametrize("live", ["http"], indirect=True)
@pytest.mark.parametrize("mode", ["bm25", "fuzzy", "hybrid"])
def test_the_gateways_own_search_modes_repeat_too(live, monkeypatch, mode):
    read_rows = gateway._search_backends_for_repo
    left, stores = [_publish], []

    def backends(ctx):
        found = read_rows(ctx)
        stores.append(ctx.sqlite_store)
        if left:
            left.pop()(live)
        return found

    monkeypatch.setattr(gateway, "_search_backends_for_repo", backends)
    files, refusal = _ask(live, "search_code", mode=mode)
    assert refusal is None and "new0.py" in files
    assert len(stores) == 2 and all(isinstance(store, SQLiteStore) for store in stores)
    assert stores[0] is not stores[1]


@pytest.mark.parametrize("live", ["stdio"], indirect=True)
def test_a_tool_that_writes_is_never_repeated(live, monkeypatch):
    calls = []

    def overtaken(selector):
        calls.append(selector)

    monkeypatch.setattr(live.server.repo_resolver, "resolve_ready", overtaken)
    for tool in ("reindex", "write_summaries"):
        calls.clear()
        answer = live.server.call_tool(tool, {"repository": str(live.path)})
        assert answer["code"] == "index_unavailable" and len(calls) == 1, json.dumps(answer)
