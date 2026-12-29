import pytest

from mcp_server.indexing.github_issues import normalize_github_issue
from mcp_server.storage.sqlite_store import SQLiteStore


def _history_record(number: int, issue_type: str, updated_at: str, *, repo: str = "owner/repo"):
    issue = {
        "number": number,
        "title": f"{issue_type} issue {number}",
        "labels": [{"name": issue_type.replace("_", "-")}],
        "state": "closed",
        "createdAt": "2026-07-01T00:00:00Z",
        "updatedAt": updated_at,
        "closedAt": "2026-07-02T00:00:00Z",
        "url": f"https://github.com/{repo}/issues/{number}",
        "body": "Learning: Stable dedupe",
    }
    return normalize_github_issue(issue, repo=repo, include_body_learnings=True)


def test_history_issue_documents_upsert_by_stable_chunk_key(sqlite_store):
    repo_id = sqlite_store.create_repository("/repo", "repo")
    first = _history_record(11, "reflection", "2026-07-02T00:00:00Z")
    second = _history_record(11, "reflection", "2026-07-03T00:00:00Z")

    summary = sqlite_store.upsert_history_issue_documents(repo_id, [second, first])
    assert summary == {"stored": 1, "skipped": 1}
    assert sqlite_store.upsert_history_issue_documents(repo_id, [first, second]) == {
        "stored": 0,
        "skipped": 2,
    }
    hits = sqlite_store.search_chunks_by_source_metadata(source_type="history")
    assert hits[0]["source_metadata"]["records"] == [second]

    with sqlite_store._get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) FROM code_chunks").fetchone()
    assert row[0] == 1


def test_history_issue_storage_round_trips_normalized_metadata(sqlite_store):
    repo_id = sqlite_store.create_repository("/repo", "repo")
    record = _history_record(12, "retrospective", "2026-07-04T00:00:00Z")

    sqlite_store.upsert_history_issue_documents(repo_id, [record])

    results = sqlite_store.search_chunks_by_source_metadata(
        source_type="history",
        history_labels=["retrospective"],
        history_repos=["owner/repo"],
        limit=5,
    )

    assert len(results) == 1
    stored_record = results[0]["source_metadata"]["records"][0]
    assert stored_record["repo"] == "owner/repo"
    assert stored_record["learnings"] == ["Stable dedupe"]


def test_history_issue_storage_filters_exclude_source_code_and_friction_chunks(sqlite_store):
    repo_id = sqlite_store.create_repository("/repo", "repo")
    file_id = sqlite_store.store_file(repo_id, "/repo/file.py", "file.py", language="python")
    sqlite_store.store_chunk(
        file_id=file_id,
        content="# TODO: regular chunk",
        content_start=0,
        content_end=21,
        line_start=1,
        line_end=1,
        chunk_id="chunk-1",
        node_id="node-1",
        treesitter_file_id="ts-1",
    )
    sqlite_store.upsert_history_issue_documents(
        repo_id,
        [_history_record(13, "reflection", "2026-07-05T00:00:00Z")],
    )

    history_results = sqlite_store.search_chunks_by_source_metadata(
        source_type="history",
        history_labels=["reflection"],
        limit=5,
    )
    friction_results = sqlite_store.search_chunks_by_source_metadata(
        source_type="friction",
        friction_categories=["todo"],
        limit=5,
    )

    assert len(history_results) == 1
    assert len(friction_results) == 1
    assert history_results[0]["file"] != friction_results[0]["file"]


def test_history_query_filters_and_ranks_before_limit(sqlite_store):
    repo_id = sqlite_store.create_repository("/repo", "repo")
    unrelated = _history_record(11, "reflection", "2026-07-05T00:00:00Z")
    weak = _history_record(12, "reflection", "2026-07-05T00:00:00Z")
    weak["summary"] = "quasar " + "unrelated " * 200
    strong = _history_record(99, "reflection", "2026-07-05T00:00:00Z")
    strong["summary"] = "quasar quasar quasar"
    sqlite_store.upsert_history_issue_documents(repo_id, [unrelated, weak, strong])
    result = sqlite_store.search_chunks_by_source_metadata(
        query="quasar",
        source_type="history",
        history_labels=["reflection"],
        limit=1,
    )
    assert len(result) == 1
    assert result[0]["source_metadata"]["records"][0]["number"] == 99
    assert (
        sqlite_store.search_chunks_by_source_metadata(query="absenttoken", source_type="history")
        == []
    )
    assert (
        sqlite_store.search_chunks_by_source_metadata(
            query="quasar", source_type="history", limit=0
        )
        == []
    )


def test_filtered_query_cannot_match_a_different_chunk_in_same_file(sqlite_store):
    repo_id = sqlite_store.create_repository("/repo", "repo")
    reflection = _history_record(11, "reflection", "2026-07-05T00:00:00Z")
    retrospective = _history_record(11, "retrospective", "2026-07-05T00:00:00Z")
    retrospective["summary"] = "uniquemarker"
    sqlite_store.upsert_history_issue_documents(repo_id, [reflection, retrospective])
    assert (
        sqlite_store.search_chunks_by_source_metadata(
            query="uniquemarker",
            source_type="history",
            history_labels=["reflection"],
        )
        == []
    )


def _history_ids(store: SQLiteStore) -> dict[tuple[str, str], int]:
    with store._get_connection() as conn:
        return {
            (row["treesitter_file_id"], row["chunk_id"]): row["file_id"]
            for row in conn.execute(
                "SELECT * FROM code_chunks WHERE language='history' AND node_id=chunk_id"
            )
        }


def test_history_revision_only_invalidates_its_own_evidence(sqlite_store: SQLiteStore) -> None:
    repo_id = sqlite_store.create_repository("/repo", "repo")
    first = _history_record(11, "phase_complete", "2026-07-02T00:00:00Z")
    second = _history_record(12, "phase_complete", first["updated_at"])
    other = _history_record(11, "phase_complete", first["updated_at"], repo="other/repo")
    sibling = _history_record(11, "reflection", first["updated_at"])
    sqlite_store.upsert_history_issue_documents(repo_id, [first, second, other, sibling])
    ids = _history_ids(sqlite_store)
    assert len({key for path, key in ids}) == 4
    for index, ((path, key), file_id) in enumerate(ids.items()):
        sqlite_store.store_chunk_summary(
            key, file_id, 0, 1, "summary", "fixture", is_authoritative=True
        )
        sqlite_store.upsert_semantic_point("fixture", key, index + 1, "main")
        if path.endswith("owner/repo/issues/11.md") and key.endswith("phase_complete"):
            changed_key = key
            file_key = path + ":file-summary"
            sqlite_store.store_chunk_summary(file_key, file_id, 0, 1, "file", "fixture")
            sqlite_store.upsert_semantic_point("extra", key + ":part:1", 101, "parts")
            sqlite_store.upsert_semantic_point("fixture", file_key, 102, "main")
    sqlite_store.upsert_history_issue_documents(repo_id, [first])
    assert not sqlite_store.get_pending_vector_deletions()
    # Equal timestamps and learning hashes need not mean equal searchable content.
    revised = {**first, "title": "TODO: newtitle", "summary": "TODO: newtitle"}
    sqlite_store.upsert_history_issue_documents(repo_id, [revised])
    assert _history_ids(sqlite_store) == ids
    assert not sqlite_store.get_chunk_summary(file_key)
    assert not sqlite_store.get_semantic_point_ids("extra", [changed_key + ":part:1"])
    assert {p["chunk_id"] for p in sqlite_store.get_pending_vector_deletions()} == {
        changed_key,
        changed_key + ":part:1",
        file_key,
    }
    for _, key in ids:
        assert bool(sqlite_store.get_chunk_summary(key)) == (key != changed_key)
        assert bool(sqlite_store.get_semantic_point_ids("fixture", [key])) == (key != changed_key)
    hits = sqlite_store.search_chunks_by_source_metadata(query="newtitle", source_type="history")
    assert len(hits) == 1
    assert hits[0]["source_metadata"]["records"] == [revised]


def test_legacy_key_migration_covers_unfetched_issues_and_rolls_back(
    sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_id = sqlite_store.create_repository("/repo", "repo")
    first = _history_record(11, "reflection", "2026-07-02T00:00:00Z")
    second = _history_record(12, "reflection", first["updated_at"])
    sqlite_store.upsert_history_issue_documents(repo_id, [first, second])
    original = _history_ids(sqlite_store)
    old_key = "history:reflection"
    with sqlite_store._get_connection() as conn:
        conn.execute(
            "UPDATE code_chunks SET chunk_id=?, node_id=?, content_end=6, line_end=11, chunk_index=99",
            (old_key, old_key),
        )
    sqlite_store.store_chunk_summary(old_key, next(iter(original.values())), 0, 1, "old", "fixture")
    sqlite_store.upsert_semantic_point("fixture", old_key, 10, "main")
    sqlite_store.upsert_semantic_point("other", old_key + ":part:1", 11, "extra")
    sqlite_store.upsert_semantic_point("other", "document:unrelated", 12, "extra")
    updated = {**first, "title": "revisedtoken", "updated_at": "2026-07-03T00:00:00Z"}

    def fail_after_debt(*args: object) -> None:
        record_debt(*args)
        raise RuntimeError("interrupted")

    record_debt = sqlite_store._record_pending_vector_deletions
    with monkeypatch.context() as patch:
        patch.setattr(sqlite_store, "_record_pending_vector_deletions", fail_after_debt)
        with pytest.raises(RuntimeError, match="interrupted"):
            sqlite_store.upsert_history_issue_documents(repo_id, [updated])
    assert [key for _, key in _history_ids(sqlite_store)] == [old_key, old_key]
    assert sqlite_store.get_chunk_summary(old_key)
    assert not sqlite_store.get_pending_vector_deletions()
    assert not sqlite_store.search_code_fts("revisedtoken")

    sqlite_store.upsert_history_issue_documents(repo_id, [updated])
    assert _history_ids(sqlite_store) == original
    from mcp_server.indexing.source_metadata import HISTORY_ISSUE_TYPES

    for _, migrated in original:
        doc = sqlite_store.get_chunk_by_chunk_id(migrated)
        assert doc["content_end"] == len(doc["content"])
        assert doc["line_end"] == len(doc["content"].splitlines())
        assert doc["chunk_index"] == HISTORY_ISSUE_TYPES.index("reflection")
    assert not sqlite_store.get_chunk_summary(old_key)
    assert {p["point_id"] for p in sqlite_store.get_pending_vector_deletions()} == {10, 11}
    assert sqlite_store.get_semantic_point_ids("other", ["document:unrelated"]) == [12]
    assert sqlite_store.search_code_fts("revisedtoken")
    assert len(sqlite_store.search_chunks_by_source_metadata(source_type="history")) == 2
    assert len(sqlite_store.get_missing_summaries()) == 2
    key, file_id = next((key, file_id) for (_, key), file_id in original.items())
    sqlite_store.store_chunk_summary(key, file_id, 0, 1, "one issue", "fixture")
    sqlite_store.upsert_semantic_point("fixture", key, 13, "main")
    assert len(sqlite_store.get_missing_summaries()) == 1
    assert len(sqlite_store.get_semantic_point_ids("fixture", [key for _, key in original])) == 1


@pytest.mark.parametrize("fingerprint", [None, "prompt"])
def test_readiness_counts_ordinary_chunks_beside_history(
    sqlite_store: SQLiteStore, fingerprint: str | None
) -> None:
    def counts() -> tuple[int, int, int]:
        evidence = sqlite_store.get_semantic_readiness_evidence(
            "fixture", expected_prompt_fingerprint=fingerprint
        )
        return tuple(
            evidence[key] for key in ("total_chunks", "missing_summaries", "missing_vectors")
        )

    repo_id = sqlite_store.create_repository("/repo", "repo")
    sqlite_store.upsert_history_issue_documents(
        repo_id, [_history_record(11, "reflection", "2026-07-02T00:00:00Z")]
    )
    assert counts() == (0, 0, 0)
    file_id = sqlite_store.store_file(repo_id, path="/repo/a.py", relative_path="a.py")
    # Only the row's own type and key tell the two kinds apart, not its language.
    sqlite_store.store_chunk(
        file_id=file_id,
        content="a = 1",
        content_start=0,
        content_end=5,
        line_start=1,
        line_end=1,
        chunk_id="ordinary",
        node_id="ordinary",
        treesitter_file_id="a.py",
        language="history",
    )
    assert counts() == (1, 1, 1)
    sqlite_store.store_chunk_summary(
        "ordinary",
        file_id,
        0,
        1,
        "summary",
        "fixture",
        is_authoritative=True,
        profile_id="fixture",
        prompt_fingerprint="prompt",
    )
    assert counts() == (1, 0, 1)
    sqlite_store.upsert_semantic_point("fixture", "ordinary", 1, "main")
    assert counts() == (1, 0, 0)
    # Either the kind or the key of a row is enough to leave it out.
    for change in ("chunk_type='code'", "chunk_type='document', chunk_id='legacy'"):
        with sqlite_store._get_connection() as conn:
            assert conn.execute(
                f"UPDATE code_chunks SET {change} WHERE chunk_id != 'ordinary'"
            ).rowcount
        assert counts() == (1, 0, 0)
