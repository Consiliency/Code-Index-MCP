"""Exercise the host shard writer against real SQLite FTS5 storage."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_server.core.path_resolver import PathResolver
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher
from mcp_server.storage.sqlite_store import SQLiteStore


@pytest.fixture
def stage(tmp_path: Path) -> Iterator[RepoContext]:
    repo, snapshot = tmp_path / "repo", tmp_path / "snapshot"
    repo.mkdir()
    snapshot.mkdir()
    resolver = PathResolver(repo, source_root=snapshot)
    with closing(SQLiteStore(str(tmp_path / "stage.db"), path_resolver=resolver)) as store:
        yield RepoContext(
            "fixture",
            store,
            snapshot,
            "main",
            SimpleNamespace(path=repo, name="fixture"),
            staging=True,
        )


def _write(ctx: RepoContext, name: str, text: str, **shard: object) -> None:
    # Use the real host persistence path without starting plugins or services.
    dispatcher = EnhancedDispatcher.__new__(EnhancedDispatcher)
    dispatcher._persist_index_shard(
        ctx, ctx.workspace_root / name, text, "python", {"chunks": [], **shard}
    )


def _measure(ctx: RepoContext, conn: sqlite3.Connection, name: str) -> tuple[int, int]:
    statements: list[str] = []
    steps = 0

    def progress() -> int:
        nonlocal steps
        steps += 1
        return 0

    conn.set_trace_callback(statements.append)
    conn.set_progress_handler(progress, 1)
    try:
        _write(ctx, name, "corpusword")
    finally:
        conn.set_progress_handler(None, 0)
        conn.set_trace_callback(None)
    clears = sum(s.lstrip().upper().startswith("DELETE FROM FTS_CODE ") for s in statements)
    return steps, clears


@pytest.mark.parametrize("prepared", [False, True])
def test_fresh_shard_work_does_not_grow_with_fts_corpus(stage: RepoContext, prepared: bool) -> None:
    store = stage.sqlite_store
    names = [f"{i:04d}.py" for i in range(129)]
    if prepared:
        # A full rebuild can keep every files row while resetting the FTS corpus.
        repo = store.ensure_repository_row(stage.registry_entry.path)
        with store._get_connection():
            for name in names:
                store.store_file(repo, stage.registry_entry.path / name, name)
        store.prepare_generation(dict.fromkeys(names, "fixture"), "fixture")

    with store._get_connection() as conn:
        samples = {}
        for i, name in enumerate(names):
            if i in (4, 5, 6, 126, 127, 128):
                samples[i], clears = _measure(stage, conn, name)
                assert clears == 0
            else:
                _write(stage, name, "corpusword")
        # FTS segment merges can charge an occasional write extra work. Compare
        # the cheapest writes in both windows, without a wall-clock threshold.
        assert min(samples[i] for i in (126, 127, 128)) < 2 * min(
            samples[i] for i in (4, 5, 6)
        ), samples
        for _ in range(2):
            _, clears = _measure(stage, conn, names[0])
            assert clears == 1
        assert tuple(
            conn.execute(
                "SELECT count(*), count(DISTINCT file_id) FROM fts_code WHERE fts_code MATCH 'corpusword'"
            ).fetchone()
        ) == (len(names), len(names))


@pytest.mark.parametrize("alternate_layout", [False, True])
def test_legacy_keys_and_unrelated_rowids_survive_typed_replacement(
    stage: RepoContext, alternate_layout: bool
) -> None:
    store = stage.sqlite_store
    repo = store.ensure_repository_row(stage.registry_entry.path)
    with store._get_connection() as conn:
        if alternate_layout:
            conn.execute("DROP TABLE fts_code")
            conn.execute("CREATE VIRTUAL TABLE fts_code USING fts5(file_id UNINDEXED, content)")
            # An existing index name alone cannot certify the column layout.
            conn.execute("CREATE INDEX idx_fts_code_owner ON fts_code_content(c0)")
        # Legacy plugins can index text paths before files even has an owner.
        # Rowid 1 belongs to the path '1', not to the soon-to-be integer ID 1.
        conn.executemany(
            "INSERT INTO fts_code(content, file_id) VALUES (?, ?)",
            [
                ("numericpath", "1"),
                ("paddedpath", "01"),
                ("orphan", "a.py"),
                ("canonical", str(stage.registry_entry.path / "a.py")),
                ("snapshot", str(stage.workspace_root / "a.py")),
                ("reused", 1),
            ],
        )
    _write(stage, "a.py", "integerowner")
    assert store.get_file("a.py")["id"] == 1
    assert not store.search_code_fts("orphan OR canonical OR snapshot OR reused")
    assert [r["file_id"] for r in store.search_code_fts("numericpath")] == ["1"]
    _write(stage, "1", "newpath")
    assert not store.search_code_fts("numericpath")
    assert [r["file_id"] for r in store.search_code_fts("integerowner")] == [1]
    assert store.remove_file("1", repo)
    assert not store.search_code_fts("newpath")
    assert [r["file_id"] for r in store.search_code_fts("integerowner")] == [1]
    assert [r["file_id"] for r in store.search_code_fts("paddedpath")] == ["01"]


def test_rename_adopts_legacy_key_and_replacement_clears_old_snapshot(stage: RepoContext) -> None:
    store = stage.sqlite_store
    repo = store.ensure_repository_row(stage.registry_entry.path)
    old = stage.workspace_root.parent / "previous" / "old.py"
    file_id = store.store_file(repo, old, "old.py")
    with store._get_connection() as conn:
        conn.execute("INSERT INTO fts_code(content, file_id) VALUES ('before', ?)", (str(old),))
    assert store.move_file("old.py", "moved.py", repo, "hash")
    (hit,) = store.search_code_fts("before")
    assert hit["file_id"] == file_id
    assert hit["file_path"] == str(stage.registry_entry.path / "moved.py")
    previous = old.with_name("moved.py")
    store.store_file(repo, previous, "moved.py", is_deleted=True)
    with store._get_connection() as conn:
        conn.execute("INSERT INTO fts_code(content, file_id) VALUES ('stale', ?)", (str(previous),))
    _write(stage, "moved.py", "after")
    assert not store.search_code_fts("before OR stale")
    assert [r["file_id"] for r in store.search_code_fts("after")] == [file_id]
    assert store.remove_file("moved.py", repo)
    assert not store.search_code_fts("after")


def test_failed_shard_rolls_back_metadata_and_fts_together(stage: RepoContext) -> None:
    store = stage.sqlite_store
    _write(stage, "old.py", "survivor", symbols=[{"name": "survivor"}])
    before = store.get_file("old.py")
    for name in ("old.py", "new.py"):
        with pytest.raises(ValueError, match="badline"):
            _write(stage, name, "broken", symbols=[{"name": "broken", "line_start": "badline"}])
    assert store.get_file("old.py") == before
    assert store.get_file("new.py") is None
    assert store.get_symbol("survivor")
    assert [r["file_id"] for r in store.search_code_fts("survivor")] == [before["id"]]
    assert not store.search_code_fts("broken")
    _write(stage, "old.py", "retry")
    assert not store.search_code_fts("survivor")
    assert [r["file_id"] for r in store.search_code_fts("retry")] == [before["id"]]


@pytest.mark.parametrize("kind,key", [("document", "note"), ("code", "history:note")])
def test_replacement_keeps_separate_retained_rendering(
    stage: RepoContext, kind: str, key: str
) -> None:
    store = stage.sqlite_store
    _write(stage, "shared.py", "obsolete")
    file_id = store.get_file("shared.py")["id"]
    store.store_chunk(
        file_id=file_id,
        content="retained",
        content_start=0,
        content_end=8,
        line_start=1,
        line_end=1,
        chunk_id=key,
        node_id=key,
        treesitter_file_id="shared.py",
        chunk_type=kind,
    )
    # An earlier writer can have left a complete, hash-matching source under
    # a text key. A document refresh must retain that source until replacement.
    with store._get_connection() as conn:
        conn.execute("UPDATE fts_code SET file_id='shared.py' WHERE file_id=?", (file_id,))
    store.rebuild_generation_indexes()
    assert [r["file_id"] for r in store.search_code_fts("obsolete")] == [file_id]
    for _ in range(2):
        _write(stage, "shared.py", "complete source")
        assert not store.search_code_fts("obsolete")
        assert [r["file_id"] for r in store.search_code_fts("complete")] == [file_id]
        assert [r["file_id"] for r in store.search_code_fts("retained")] == [file_id]
        store.rebuild_generation_indexes()
    with store._get_connection() as conn:
        assert sorted(r[0] for r in conn.execute("SELECT content FROM fts_code")) == [
            "complete source",
            "retained",
        ]
        conn.execute("INSERT INTO fts_code(fts_code) VALUES('integrity-check')")
    assert store.clear_retained_sources({"shared.py"}) == 1
    assert not store.search_code_fts("complete")
    assert [r["file_id"] for r in store.search_code_fts("retained")] == [file_id]


@pytest.mark.parametrize("embedding", [True, False])
def test_ordinary_replacement_clears_dependent_rows(stage: RepoContext, embedding: bool) -> None:
    from mcp_server.indexer.bm25_indexer import BM25Indexer

    store = stage.sqlite_store
    _write(stage, "item.py", "obsolete", symbols=[{"name": "obsolete"}])
    symbol = store.get_symbol("obsolete")[0]
    file_id = symbol["file_id"]
    BM25Indexer(store).add_document(symbol["file_path"], "obsolete", {"symbol_list": [symbol]})
    with store._get_connection() as conn:
        assert conn.execute("SELECT file_id FROM bm25_content").fetchone()[0] == file_id
        conn.execute("INSERT INTO imports(file_id, imported_path) VALUES (?, 'old')", (file_id,))
        if embedding:
            conn.execute(
                "INSERT INTO embeddings(file_id,symbol_id,embedding,model_version) "
                "VALUES (?,?,X'00','fixture')",
                (file_id, symbol["id"]),
            )
    _write(stage, "item.py", "live")
    with closing(SQLiteStore(store.db_path)) as reader:
        assert not reader.get_symbol("obsolete")
        assert not reader.search_bm25("obsolete", table="bm25_content")
        assert reader.search_bm25("live")[0]["file_id"] == file_id
        with reader._get_connection() as conn:
            for table in ("embeddings", "imports", "bm25_index_status", "bm25_symbols"):
                assert not conn.execute(f"SELECT 1 FROM {table}").fetchone()
            assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_deleted_owners_are_excluded_before_limiting(stage: RepoContext) -> None:
    store = stage.sqlite_store
    for name in ("old.py", "live.py"):
        _write(stage, name, "needle", symbols=[{"name": "needle"}])
    with store._get_connection() as conn:
        conn.execute("UPDATE files SET is_deleted=1 WHERE relative_path='old.py'")
        conn.execute("INSERT INTO fts_code(content, file_id) VALUES ('legacyword','old.py')")
    assert not store.search_code_fts("legacyword")
    for read in (
        store.search_bm25,
        store.search_code_fts,
        store.search_symbols,
        store.search_symbols_fts,
        store.search_symbols_fuzzy,
    ):
        hits = read("needle", limit=1)
        assert len(hits) == 1
        assert Path(hits[0].get("file_path") or hits[0]["filepath"]).name == "live.py"
    assert [row["relative_path"] for row in store.get_symbol("needle")] == ["live.py"]


def test_common_term_uses_indexed_file_probes(stage: RepoContext) -> None:
    store = stage.sqlite_store
    with store._get_connection() as conn:

        def lookup_cost(count: int) -> int:
            steps = 0

            def tick() -> int:
                nonlocal steps
                steps += 1
                return 0

            conn.set_progress_handler(tick, 1)
            try:
                assert len(store.search_bm25("needle", limit=count)) == count
            finally:
                conn.set_progress_handler(None, 0)
            return steps

        for i in range(65):
            _write(stage, f"{i}.py", "needle")
            if i == 4:
                small = lookup_cost(5)
        large = lookup_cost(65)
        assert large < small * 24, (small, large)


def test_legacy_filepath_bm25_cleanup_is_owner_scoped(stage: RepoContext) -> None:
    store = stage.sqlite_store
    with store._get_connection() as conn:
        conn.execute("CREATE VIRTUAL TABLE bm25_content USING fts5(filepath, content)")
        conn.execute("INSERT INTO bm25_content VALUES ('keep.py', 'untouched')")
    _write(stage, "item.py", "before")
    with store._get_connection() as conn:
        conn.executemany(
            "INSERT INTO bm25_content VALUES (?, 'before')",
            [("item.py",), (str(stage.registry_entry.path / "item.py"),)],
        )
    _write(stage, "item.py", "after")
    assert store.search_bm25("after")
    assert not store.search_bm25("before", table="bm25_content")
    assert store.search_bm25("untouched", table="bm25_content")[0]["filepath"] == "keep.py"
