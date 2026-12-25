"""Generation ownership when a committed source and a document share one file."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexer.bm25_indexer import BM25Indexer
from mcp_server.storage.git_index_manager import StagedRebuildError
from mcp_server.storage.search_readers import lexical_candidate
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.test_git_inventory_publication import _baseline, _commit, _rows
from tests.test_history_issue_storage import _history_record
from tests.test_v13_data_storage import runtime  # noqa: F401

SOURCE = "def oldsource():\n    return 'lexicalonly'\n"


def _attach_document(store: SQLiteStore, file_id: int) -> int:
    symbol = store.store_symbol(file_id, "KeepDocument", "document", 1, 1)
    store.store_chunk(
        file_id=file_id,
        symbol_id=symbol,
        content="retainedtext",
        content_start=0,
        content_end=12,
        line_start=1,
        line_end=1,
        chunk_id="document:note",
        node_id="document:note",
        treesitter_file_id="note",
        chunk_type="document",
        metadata={"owner": "keep"},
    )
    store.store_reference(symbol, file_id, 1)
    store.store_chunk_summary("document:note", file_id, 0, 12, "retained summary", "fixture")
    store.upsert_semantic_point("fixture", "document:note", 101, "fixture")
    return symbol


def _mixed_source(runtime: tuple, with_chunk: bool) -> tuple[int, int]:
    repo, _, repo_id, _, manager = runtime
    (repo / "hello.py").write_text(SOURCE)
    _baseline(repo, manager, repo_id)
    store = manager._resolve_ctx(repo_id).sqlite_store
    source = store.get_symbol("oldsource")[0]
    file_id = source["file_id"]
    store.delete_chunks_for_file(file_id)
    if with_chunk:
        store.store_chunk(
            file_id=file_id,
            symbol_id=source["id"],
            content="def oldsource():",
            content_start=0,
            content_end=16,
            line_start=1,
            line_end=1,
            chunk_id="code:old",
            node_id="code:old",
            treesitter_file_id="hello.py",
        )
    document = _attach_document(store, file_id)
    store.store_reference(source["id"], file_id, 1)
    store.store_chunk_summary("code:old", file_id, 0, 16, "old summary", "fixture")
    store.upsert_semantic_point("fixture", "code:old:part:0", 202, "fixture")
    store.upsert_semantic_point("fixture", "hello.py:file-summary", 303, "fixture")
    with store._get_connection() as conn:
        conn.execute('UPDATE files SET metadata=\'{"owner":"oldsource"}\' WHERE id=?', (file_id,))
        conn.execute(
            "INSERT INTO imports(file_id, imported_path) VALUES (?, 'oldsource')", (file_id,)
        )
        conn.execute(
            "INSERT INTO embeddings(file_id, symbol_id, embedding, model_version) "
            "VALUES (?, ?, X'00', 'fixture')",
            (file_id, source["id"]),
        )
        conn.executemany(
            "INSERT INTO fts_code(content, file_id) VALUES ('oldsource', ?)",
            [("hello.py",), (str(repo / "hello.py"),)],
        )
    BM25Indexer(store).add_document(str(repo / "hello.py"), SOURCE, {"symbol_list": [source]})
    return file_id, document


@pytest.mark.parametrize("with_chunk", [False, True])
@pytest.mark.parametrize("full", [False, True])
def test_deleted_source_leaves_only_document(runtime: tuple, with_chunk: bool, full: bool) -> None:
    repo, registry, repo_id, _, manager = runtime
    file_id, document = _mixed_source(runtime, with_chunk)
    previous = registry.get(repo_id).index_path
    (repo / "hello.py").unlink()
    head = _commit(repo)
    result = manager.sync_repository_index(repo_id, force_full=full)
    assert result.action == ("full_index" if full else "incremental_update"), result.error
    published = registry.get(repo_id)
    assert published.last_indexed_commit == head
    assert ReadinessClassifier.classify_registered(published).ready
    with closing(sqlite3.connect(previous.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        assert old.execute("SELECT 1 FROM symbols WHERE name='oldsource'").fetchone()
    with closing(SQLiteStore(str(published.index_path))) as store:
        assert not store.get_symbol("oldsource")
        assert not store.search_symbols_fts("oldsource")
        assert not store.search_code_fts("oldsource")
        assert not store.search_code_fts("lexicalonly")
        assert store.get_symbol("KeepDocument")[0]["id"] == document
        assert store.search_symbols_fts("KeepDocument")
        assert store.search_code_fts("retainedtext")
        note = store.get_chunk_by_chunk_id("document:note")
        assert note["symbol_id"] == document
        assert json.loads(note["metadata"])["owner"] == "keep"
        assert store.get_chunk_by_chunk_id("code:old") is None
        assert store.get_chunk_summary("document:note")["summary_text"] == "retained summary"
        assert store.get_chunk_summary("code:old") is None
        assert store.get_semantic_point_ids("fixture", ["document:note"]) == [101]
        assert {p["point_id"] for p in store.get_pending_vector_deletions()} == {202, 303}
        row = store.get_file("hello.py")
        assert row["id"] == file_id
        assert all(
            row[key] is None
            for key in ("hash", "content_hash", "size", "language", "last_modified", "indexed_at")
        )
        assert "oldsource" not in (row["metadata"] or "")
        with store._get_connection() as conn:
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()
            assert [r[0] for r in conn.execute("SELECT symbol_id FROM symbol_references")] == [
                document
            ]
            assert [
                r[0]
                for r in conn.execute("SELECT content FROM fts_code WHERE file_id=?", (file_id,))
            ] == ["retainedtext"]
            for table in (
                "imports",
                "embeddings",
                "bm25_content",
                "bm25_index_status",
                "bm25_symbols",
            ):
                assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
    if not full:
        incremental = _rows(published.index_path)
        rebuilt = manager.sync_repository_index(repo_id, force_full=True)
        assert rebuilt.action == "full_index", rebuilt.error
        assert _rows(registry.get(repo_id).index_path) == incremental


@pytest.mark.parametrize("content", ["print('hello')\n", "retainedtext"])
def test_document_and_matching_file_hash_do_not_prove_source_coverage(
    runtime: tuple, content: str
) -> None:
    repo, _, _, store, manager = runtime
    (repo / "hello.py").write_text(content)
    digest = hashlib.sha256((repo / "hello.py").read_bytes()).hexdigest()
    file_id = store.store_file(store.ensure_repository_row(repo), repo / "hello.py", "hello.py")
    _attach_document(store, file_id)
    store.rebuild_generation_indexes()
    with pytest.raises(StagedRebuildError, match="lacks"):
        manager._index_path_has_durable_rows(store, {"hello.py": digest})


@pytest.mark.parametrize("with_chunk", [False, True])
def test_shared_source_remains_searchable_until_replaced(runtime: tuple, with_chunk: bool) -> None:
    repo, registry, repo_id, _, manager = runtime
    _, document = _mixed_source(runtime, with_chunk)
    (repo / "unrelated.py").write_text("def unrelated(): pass\n")
    _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.get_symbol("oldsource")
    assert store.search_code_fts("lexicalonly")
    assert store.search_code_fts("retainedtext")
    assert store.get_symbol("KeepDocument")[0]["id"] == document

    (repo / "hello.py").write_text("def replacement(): pass\n")
    _commit(repo)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    assert ReadinessClassifier.classify_registered(registry.get(repo_id)).ready
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert not store.get_symbol("oldsource")
    assert not store.search_code_fts("oldsource")
    assert not store.search_code_fts("lexicalonly")
    assert store.get_symbol("replacement")
    assert store.search_code_fts("replacement")
    assert store.search_code_fts("retainedtext")
    assert store.get_symbol("KeepDocument")[0]["id"] == document


def test_unexpected_source_symbol_without_chunk_blocks_publication(runtime: tuple) -> None:
    repo, _, _, store, manager = runtime
    file_id = store.store_file(store.ensure_repository_row(repo), repo / "hello.py", "hello.py")
    _attach_document(store, file_id)
    store.store_symbol(file_id, "oldsource", "function", 1, 1)
    with pytest.raises(StagedRebuildError, match="content hashes"):
        manager._index_path_has_durable_rows(store, {})


def test_rename_does_not_move_or_replace_the_document(runtime: tuple) -> None:
    repo, _, repo_id, _, manager = runtime
    file_id, document = _mixed_source(runtime, False)
    for old, new in (("hello.py", "moved.py"), ("moved.py", "hello.py")):
        (repo / old).rename(repo / new)
        _commit(repo)
        result = manager.sync_repository_index(repo_id)
        assert result.action == "incremental_update", result.error
        store = manager._resolve_ctx(repo_id).sqlite_store
        assert store.get_file("hello.py")["id"] == file_id
        assert store.get_symbol("KeepDocument")[0]["id"] == document
        assert store.search_code_fts("retainedtext")[0]["file_id"] == file_id
        assert [s["file_path"] for s in store.get_symbol("oldsource")] == [str(repo / new)]
        assert [s["file_path"] for s in store.search_code_fts("lexicalonly")] == [str(repo / new)]


def test_lexical_only_source_survives_refresh_but_not_removal(runtime: tuple) -> None:
    repo, _, _, store, manager = runtime
    path = repo / "hello.py"
    file_id = store.store_file(store.ensure_repository_row(repo), path, "hello.py")
    _attach_document(store, file_id)
    with store._get_connection() as conn:
        conn.execute(
            "INSERT INTO fts_code(content, file_id) VALUES (?, ?)", (path.read_text(), file_id)
        )
    store.rebuild_generation_indexes()
    store.rebuild_fts_code()
    assert manager._index_path_has_durable_rows(
        store, {"hello.py": hashlib.sha256(path.read_bytes()).hexdigest()}
    )
    assert store.search_code_fts("hello") and store.search_code_fts("retainedtext")
    assert store.clear_retained_sources({"hello.py"}) == 1
    store.rebuild_generation_indexes()
    store.rebuild_fts_code()
    assert manager._index_path_has_durable_rows(store, {})
    assert not store.search_code_fts("hello") and store.search_code_fts("retainedtext")


@pytest.mark.parametrize("full", [False, True])
def test_legacy_lexical_only_deletion_clears_metadata_before_refresh(
    runtime: tuple, full: bool
) -> None:
    repo, _, repo_id, _, manager = runtime
    path = repo / "hello.py"
    path.write_text("# legacyonly\n")
    _baseline(repo, manager, repo_id)
    store = manager._resolve_ctx(repo_id).sqlite_store
    file_id = store.get_file("hello.py")["id"]
    store.delete_chunks_for_file(file_id)
    document = _attach_document(store, file_id)
    with store._get_connection() as conn:
        assert [
            r[0] for r in conn.execute("SELECT id FROM symbols WHERE file_id=?", (file_id,))
        ] == [document]
        conn.execute(
            "UPDATE fts_code SET file_id=? WHERE file_id=?",
            (str(path) if full else "hello.py", file_id),
        )
    path.unlink()
    _commit(repo)
    result = manager.sync_repository_index(repo_id, force_full=full)
    assert result.action == ("full_index" if full else "incremental_update"), result.error
    store = manager._resolve_ctx(repo_id).sqlite_store
    row = store.get_file("hello.py")
    assert all(row[key] is None for key in ("hash", "content_hash", "language", "size"))
    assert not store.search_code_fts("legacyonly")
    assert store.search_code_fts("retainedtext")
    assert store.get_symbol("KeepDocument")[0]["id"] == document
    assert store.get_semantic_point_ids("fixture", ["document:note"]) == [101]


def test_identical_lexical_only_source_and_document_remain_independent(runtime: tuple) -> None:
    repo, _, _, store, manager = runtime
    path = repo / "hello.py"
    path.write_text("retainedtext")
    file_id = store.store_file(store.ensure_repository_row(repo), path, "hello.py")
    _attach_document(store, file_id)
    store.rebuild_generation_indexes()
    with store._get_connection() as conn:
        conn.execute(
            "INSERT INTO fts_code(content, file_id) VALUES ('retainedtext', ?)", (file_id,)
        )
    for _ in range(2):
        store.rebuild_generation_indexes()
        assert manager._index_path_has_durable_rows(
            store, {"hello.py": hashlib.sha256(path.read_bytes()).hexdigest()}
        )
        with store._get_connection() as conn:
            assert [row[0] for row in conn.execute("SELECT content FROM fts_code")] == [
                "retainedtext",
                "retainedtext",
            ]
    assert store.clear_retained_sources({"hello.py"}) == 1
    assert manager._index_path_has_durable_rows(store, {})
    assert store.search_code_fts("retainedtext")


@pytest.mark.parametrize("relative", ["hello.py", "2"])
@pytest.mark.parametrize("legacy_first", [True, False])
def test_staged_dedup_keeps_chunk_owner_over_legacy_path(
    runtime: tuple, relative: str, legacy_first: bool
) -> None:
    repo, _, _, store, manager = runtime
    path = repo / relative
    text = "def fn():\n    # TODO alpha\n    pass"
    path.write_text(text)
    file_id = store.store_file(store.ensure_repository_row(repo), path, relative)
    store.store_chunk(file_id, text, 0, len(text), 1, 3, "fn", "node", "fixture")
    keys = (relative, file_id) if legacy_first else (file_id, relative)
    with store._get_connection() as conn:
        conn.executemany(
            "INSERT INTO fts_code(content, file_id) VALUES (?, ?)",
            [(text, keys[0]), (text, keys[1]), ("obsolete", str(path))],
        )
    expected = {relative: hashlib.sha256(text.encode()).hexdigest()}
    store.rebuild_generation_indexes(admitted_hashes=expected)
    assert manager._index_path_has_durable_rows(store, expected)
    (row,) = store.search_bm25("TODO")
    hit = lexical_candidate(store, row, ["TODO"], include_source_metadata=True)
    assert (hit["line"], hit["line_end"]) == (1, 3)
    assert hit["source_metadata"]["records"][0]["category"] == "todo"
    assert not store.search_bm25("obsolete")


def test_identical_unchunked_source_uses_fts_evidence_across_pages(runtime: tuple) -> None:
    repo, _, _, store, _ = runtime
    path = repo / "hello.py"
    text = "# TODO sharedtoken"
    path.write_text(text)
    file_id = store.store_file(store.ensure_repository_row(repo), path, "hello.py")
    store.store_chunk(
        file_id,
        text,
        0,
        len(text),
        41,
        41,
        "document:paged",
        "note",
        "fixture",
        chunk_type="document",
    )
    store._refresh_fts_code_for_file(file_id, source=text)
    pages = [store.search_bm25("sharedtoken", limit=1, offset=offset) for offset in range(2)]
    rows = [row for (row,) in pages]
    assert len({row["_fts_rowid"] for row in rows}) == 2
    hits = [
        lexical_candidate(store, row, ["sharedtoken"], include_source_metadata=True) for row in rows
    ]
    source, document = sorted(hits, key=lambda hit: hit["line"])
    assert source["line"] == 1 and "source_metadata" not in source
    assert document["line"] == 41
    assert document["source_metadata"]["records"][0]["category"] == "todo"


@pytest.mark.parametrize("mixed", [False, True])
def test_symbol_and_partial_text_cannot_prove_lexical_coverage(runtime: tuple, mixed: bool) -> None:
    repo, _, _, store, manager = runtime
    path = repo / "hello.py"
    path.write_text(SOURCE)
    file_id = store.store_file(store.ensure_repository_row(repo), path, "hello.py")
    if mixed:
        _attach_document(store, file_id)
    store.store_symbol(file_id, "oldsource", "function", 1, 2)
    with store._get_connection() as conn:
        conn.execute(
            "INSERT INTO fts_code(content, file_id) VALUES ('def oldsource():', ?)", (file_id,)
        )
    with pytest.raises(StagedRebuildError, match="lexical"):
        manager._index_path_has_durable_rows(
            store, {"hello.py": hashlib.sha256(path.read_bytes()).hexdigest()}
        )


@pytest.mark.parametrize("with_chunk", [False, True])
def test_history_mutation_repairs_copied_mixed_source_from_snapshot(
    runtime: tuple, with_chunk: bool
) -> None:
    repo, registry, repo_id, _, manager = runtime
    file_id, document = _mixed_source(runtime, with_chunk)
    resolver = RepoResolver(registry, manager.store_registry)
    resolver._index_manager = manager
    ctx = resolver.resolve_ready(repo)
    assert ctx is not None
    store = ctx.sqlite_store
    # An older generation combined stored chunks, losing the source-only term.
    store._refresh_fts_code_for_file(file_id)
    assert not store.search_code_fts("lexicalonly")
    assert store.get_symbol("oldsource") and store.search_code_fts("retainedtext")
    record = _history_record(91, "reflection", "2026-07-05T00:00:00Z")
    resolver.mutate(
        ctx,
        lambda stage: stage.sqlite_store.upsert_history_issue_documents(
            stage.sqlite_store.ensure_repository_row(repo), [record]
        ),
    )
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert store.search_chunks_by_source_metadata(source_type="history")
    assert store.get_symbol("KeepDocument")[0]["id"] == document
    assert store.get_symbol("oldsource") and store.search_code_fts("lexicalonly")
    with store._get_connection() as conn:
        assert sorted(
            row[0]
            for row in conn.execute("SELECT content FROM fts_code WHERE file_id=?", (file_id,))
        ) == [SOURCE, "retainedtext"]


def test_repair_requires_admitted_normalized_snapshot(runtime: tuple, tmp_path: Path) -> None:
    repo, _, _, store, manager = runtime
    root = tmp_path / "snapshot"
    root.mkdir()
    store.path_resolver.source_root = root
    snapshot = root / "hello.py"
    text = "# café\ncommittedterm = 1\n"
    digest = hashlib.sha256(text.encode()).hexdigest()
    admitted = {"hello.py": digest}
    file_id = store.store_file(
        store.ensure_repository_row(repo), repo / "hello.py", "hello.py", content_hash=digest
    )
    _attach_document(store, file_id)
    store.store_symbol(file_id, "committedterm", "variable", 2, 2)
    snapshot.write_bytes(text.replace("\n", "\r\n").encode("latin-1"))
    store.rebuild_generation_indexes(admitted_hashes={})
    assert not store.search_code_fts("committedterm")
    assert store.search_code_fts("retainedtext")
    snapshot.write_text("uncommittedterm = 2\n")
    with pytest.raises(ValueError, match="differs from the committed snapshot"):
        store.rebuild_generation_indexes(admitted_hashes=admitted)
    assert store.search_code_fts("retainedtext") and not store.search_code_fts("uncommittedterm")
    snapshot.write_bytes(text.replace("\n", "\r\n").encode("latin-1"))
    store.rebuild_generation_indexes(admitted_hashes=admitted)
    assert manager._index_path_has_durable_rows(store, admitted)
    assert store.search_code_fts("committedterm") and store.search_code_fts("retainedtext")


def test_full_preparation_does_not_restore_deferred_mixed_source(
    runtime: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server.utils.grammar_cache import GrammarAvailability

    repo, _, repo_id, _, manager = runtime
    (repo / "guide.md").write_text("# Available\n")
    _, document = _mixed_source(runtime, False)
    monkeypatch.setattr(
        manager, "_grammar_availability", lambda: GrammarAvailability({"python": ("python",)})
    )
    result = manager.sync_repository_index(repo_id, force_full=True)
    assert result.action == "full_index", result.error
    assert result.degraded_languages["python"]["deferred_files"] == 2
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert not store.search_code_fts("lexicalonly") and not store.get_symbol("oldsource")
    assert store.search_code_fts("retainedtext")
    assert store.get_symbol("KeepDocument")[0]["id"] == document
    assert store.get_file("hello.py")["content_hash"] is None


def test_retained_refresh_scans_fts_once_and_distinguishes_text_keys(runtime: tuple) -> None:
    repo, _, _, store, _ = runtime
    repository = store.ensure_repository_row(repo)
    digest = hashlib.sha256(SOURCE.encode()).hexdigest()
    with store._get_connection() as conn:
        for index in range(12):
            relative = str(index)
            file_id = store.store_file(repository, repo / relative, relative, content_hash=digest)
            store.store_chunk(
                file_id=file_id,
                content="note",
                content_start=0,
                content_end=4,
                line_start=1,
                line_end=1,
                chunk_id=f"history:{index}",
                node_id=f"history:{index}",
                treesitter_file_id=relative,
                chunk_type="document",
            )
            # The text path '1' is owned by the second file, not integer id 1.
            if index:
                conn.execute(
                    "INSERT INTO fts_code(content, file_id) VALUES (?, ?)", (SOURCE, relative)
                )
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            store.rebuild_generation_indexes()
        finally:
            conn.set_trace_callback(None)
        scans = [
            sql
            for sql in statements
            if sql.startswith("SELECT ") and " FROM fts_code" in sql and "WHERE rowid" not in sql
        ]
        assert len(scans) <= 1, scans
        assert sorted(
            row[0]
            for row in conn.execute("SELECT file_id FROM fts_code WHERE content=?", (SOURCE,))
        ) == list(range(2, 13))
