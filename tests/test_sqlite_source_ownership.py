"""Generation ownership when a committed source and a document share one file."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing

import pytest

from mcp_server.health.repository_readiness import ReadinessClassifier
from mcp_server.indexer.bm25_indexer import BM25Indexer
from mcp_server.storage.git_index_manager import StagedRebuildError
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.test_git_inventory_publication import _baseline, _commit, _rows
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
