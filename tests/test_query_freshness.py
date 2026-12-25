"""A live build can start after admission, while a query still reads commit A."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from mcp_server import ClientSearchOptions, IndexItClient, open_client
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo, git, git_head


def _query(reader: Any, tool: str, selector: str, term: str) -> dict[str, Any]:
    if not isinstance(reader, IndexItClient):
        key = "query" if tool == "search_code" else "symbol"
        return reader.call_tool(tool, {"repository": selector, key: term})
    if tool == "search_code":
        return asdict(reader.search_code(ClientSearchOptions(query=term, repository=selector)))
    return asdict(reader.symbol_lookup(term, repository=selector))


@pytest.mark.parametrize("surface", ["python", "stdio"])
@pytest.mark.parametrize("tool", ["search_code", "symbol_lookup"])
@pytest.mark.parametrize("scenario", ["hit", "miss", "lost_owner", "dirty", "swapped"])
def test_rebuild_starts_during_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str, tool: str, scenario: str
) -> None:
    path, repo_id = build_temp_repo(
        tmp_path, "overlap", seed_files={"alpha.py": "def alpha_token():\n    return 1\n"}
    )
    indexed = git_head(path)
    term = "beta_token" if scenario == "miss" else "alpha_token"
    selector = str(path) if surface == "stdio" else repo_id
    with boot_test_server(tmp_path, [path]) as server, ExitStack() as cleanup:
        cleanup.callback(server.store_registry.shutdown)
        cleanup.callback(server.dispatcher.shutdown)
        reader = server
        if surface == "python":
            reader = cleanup.enter_context(open_client(registry_path=tmp_path / "registry.json"))
        if scenario == "miss":
            # A degraded-coverage warning must coexist with the stale note.
            store = server.store_registry.get(repo_id)
            with store._get_connection() as conn:
                store.set_grammar_degradation(
                    conn, {"languages": {"rust": {"grammars": ["rust"], "deferred_files": 1}}}
                )
        manager = server.repo_resolver._index_manager
        method = "search" if tool == "search_code" else "lookup"
        dispatch = getattr(reader.dispatcher, method)
        checkpoint = manager._rebuild_checkpoint
        read = Event()
        resume = Event()

        def pause_dispatch(*args: Any, **kwargs: Any) -> Any:
            result = dispatch(*args, **kwargs)
            if method == "search":
                result = list(result)
            assert bool(result) == (scenario != "miss")
            read.set()
            assert resume.wait(10), "writer did not reach the expected stage"
            return result

        def hold_publication(stage: str) -> None:
            checkpoint(stage)
            if stage != "before_publish" or scenario == "swapped":
                return
            assert server.repo_resolver.classify(path).serving_stale
            owner = path / ".mcp-index" / "rebuild-owner.json"
            source = path / "beta.py"
            if scenario == "lost_owner":
                record = owner.read_bytes()
                owner.unlink()
            if scenario == "dirty":
                source.write_text("# changed during rebuild\n")
            try:
                resume.set()
                pending.result(timeout=10)
            finally:
                if scenario == "lost_owner":
                    owner.write_bytes(record)
                if scenario == "dirty":
                    git(path, "restore", "beta.py")

        monkeypatch.setattr(reader.dispatcher, method, pause_dispatch)
        monkeypatch.setattr(manager, "_rebuild_checkpoint", hold_publication)
        assert server.repo_resolver.classify(path).ready
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(_query, reader, tool, selector, term)
            try:
                assert read.wait(10), "query did not reach dispatch"
                (path / "beta.py").write_text("def beta_token():\n    return 2\n")
                git(path, "add", "beta.py")
                git(path, "commit", "-m", "advance checkout to B")
                target = git_head(path)
                sync = manager.sync_repository_index(repo_id)
                assert sync.action in {"incremental_update", "full_index"}, sync
                assert server.registry.get(repo_id).last_indexed_commit == target
                assert resume.is_set() == (scenario != "swapped")
            finally:
                resume.set()
            response = pending.result(timeout=10)

        if scenario == "swapped":
            # The query was run again and answered from the published generation.
            if tool == "search_code":
                rows = response if isinstance(response, list) else response["results"]
                assert [Path(row["file"]).name for row in rows] == ["alpha.py"]
            else:
                assert Path(response["defined_in"]).name == "alpha.py"
            if surface == "python":
                assert response["index_unavailable"] is None
                assert response["readiness"]["state"] == "ready"
                assert response["readiness"]["last_indexed_commit"] == target
            return
        if scenario in {"lost_owner", "dirty"}:
            refusal = response if surface == "stdio" else response["index_unavailable"]
            assert refusal["code"] == "index_unavailable"
            assert refusal["safe_fallback"] == "native_search"
            assert refusal["readiness"]["state"] and not refusal["readiness"]["ready"]
            assert not response.get("results") and not response.get("found")
            return

        assert isinstance(response, dict), response
        readiness = response["readiness"]
        assert readiness["state"] == "stale_commit" and not readiness["ready"]
        assert readiness["last_indexed_commit"] == indexed
        assert readiness["current_commit"] == target
        assert readiness["rebuild"]["in_progress"] is True
        assert readiness["rebuild"]["target_commit"] == target
        assert readiness["requested_path"] == (str(path) if surface == "stdio" else None)
        if surface == "stdio":
            assert indexed[:12] in response["note"] and target[:12] in response["note"]
            if scenario == "miss":
                assert response["coverage"]["state"] == "degraded"
                assert "rust" in response["note"]
        if tool == "search_code":
            assert not response.get("code")
            assert [Path(row["file"]).name for row in response["results"]] == (
                [] if scenario == "miss" else ["alpha.py"]
            )
        elif surface == "python":
            assert response["found"] == (scenario == "hit")
        elif scenario == "miss":
            assert response["result"] == "not_found"
        else:
            assert response["symbol"] == term and response["line"] == 1
