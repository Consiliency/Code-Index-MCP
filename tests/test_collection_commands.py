"""`mcp-index repository collections`: listing and retiring Qdrant collections.

The Qdrant client is a stand-in; no test contacts a server.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from qdrant_client import QdrantClient

from mcp_server.artifacts.semantic_namespace import (
    VECTOR_CREATOR_FILE,
    SemanticNamespaceResolver,
    vector_creator,
)
from mcp_server.cli import cli
from mcp_server.core.repo_context import RepoContext
from mcp_server.indexing.lock_registry import lock_registry
from mcp_server.storage.git_index_manager import GitAwareIndexManager
from mcp_server.storage.repository_registry import RepositoryRegistry
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry
from tests.test_issue_145_rebuild_decisions import _commit_all
from tests.test_v13_data_storage import _build_semantic_fixture, runtime  # noqa: F401

REPO_ID = "0123456789abcdef"
KEY = "synthetic-key-value"
LIVE, OLD, PINNED = "a" * 32, "b" * 32, "c" * 32
LIVE_NS, OLD_NS, PINNED_NS, RETIRED_NS = "1" * 32, "2" * 32, "3" * 32, "4" * 32
RETIRED_2_NS, COPIED_NS, REGISTRATION = "8" * 32, "9" * 32, "f" * 32


def _name(namespace: str, repo_id: str = REPO_ID) -> str:
    return SemanticNamespaceResolver().resolve_collection_name(repo_id, "oss_high", namespace)


IN_SERVICE, SUPERSEDED, PIN, RETIRED = map(_name, (LIVE_NS, OLD_NS, PINNED_NS, RETIRED_NS))
RETIRED_2, COPIED = _name(RETIRED_2_NS), _name(COPIED_NS)
SAME_PATH_ELSEWHERE = _name("5" * 32)
OTHER_REPOSITORY = _name("6" * 32, "another-repository")


class FakeQdrant:
    """Collections by name: ``[points, vector size]``."""

    def __init__(self, stored):
        self.stored = {name: list(value) for name, value in stored.items()}
        self.deleted = []
        self.fail_on = {}
        self.on_delete = None
        self.list_error = None

    def get_collections(self):
        if self.list_error:
            raise self.list_error
        return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in self.stored])

    def get_collection(self, name):
        vectors = SimpleNamespace(size=self.stored[name][1])
        return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(vectors=vectors)))

    def count(self, collection_name, exact):
        assert exact
        return SimpleNamespace(count=self.stored[collection_name][0])

    def delete_collection(self, name, timeout=None):
        if name in self.fail_on:
            raise self.fail_on[name]
        self.deleted.append(name)
        del self.stored[name]
        if self.on_delete:
            self.on_delete()
        return True

    def close(self):
        pass


def _index(path: Path, *collections: str, listed: tuple = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        for table, names in (
            ("semantic_points", collections),
            ("pending_vector_deletions", listed),
        ):
            connection.execute(f"CREATE TABLE {table} (collection TEXT)")
            connection.executemany(f"INSERT INTO {table} VALUES (?)", [(name,) for name in names])
        connection.commit()


def _set_machine(monkeypatch, tmp_path: Path, machine_id: str) -> None:
    path = tmp_path / "machine-id"
    path.write_text(machine_id + "\n")
    monkeypatch.setattr("mcp_server.artifacts.semantic_namespace._MACHINE_ID_FILES", (path,))


@pytest.fixture
def machine(tmp_path, monkeypatch):
    home = tmp_path / "home"
    repo = tmp_path / "demo"
    generations = repo / ".mcp-index" / "generations"
    home.mkdir()
    _index(generations / f"{LIVE}.db", IN_SERVICE)
    _index(generations / f"{OLD}.db", SUPERSEDED)
    # Its vectors are known only from the folder made before the first write.
    _index(generations / f"{PINNED}.db")
    (generations / f"{PINNED}.semantic" / PINNED / PINNED_NS).mkdir(parents=True)
    (generations / f"{PINNED}.keep").touch()
    _set_machine(monkeypatch, tmp_path, "0" * 32)
    here, elsewhere = vector_creator(REGISTRATION), vector_creator("a-registration-elsewhere")
    (generations / "retired-vector-namespaces.txt").write_text(
        f"{RETIRED_NS} {here}\n{RETIRED_2_NS} {here}\n{COPIED_NS} {elsewhere}\n"
    )
    registry = tmp_path / "registry.json"
    row = {
        "name": "demo",
        "path": str(repo),
        "index_path": str(generations / f"{LIVE}.db"),
        "index_location": str(repo / ".mcp-index"),
        "index_generation": LIVE,
        "registration_id": REGISTRATION,
    }
    registry.write_text(json.dumps({REPO_ID: row}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry))
    monkeypatch.setenv(
        "QDRANT_URL", "http://someone:url-password@qdrant.invalid:6333/?token=url-token"
    )
    monkeypatch.setenv("QDRANT_API_KEY", KEY)
    monkeypatch.delenv("QDRANT_USE_SERVER", raising=False)
    profiles = {"oss_high": {"build_metadata": {"collection_name": "configured"}}}
    monkeypatch.setattr(
        "mcp_server.cli.collection_commands.get_settings",
        lambda: SimpleNamespace(get_semantic_profiles_config=lambda: profiles),
    )
    server = FakeQdrant(
        {
            IN_SERVICE: (10, 4096),
            SUPERSEDED: (20, 4096),
            PIN: (30, 4096),
            RETIRED: (40, 4096),
            RETIRED_2: (70, 4096),
            COPIED: (75, 4096),
            SAME_PATH_ELSEWHERE: (50, 4096),
            OTHER_REPOSITORY: (60, 4096),
            "configured": (0, 4096),
            "code-embeddings-python": (80, 1024),
            "someone-elses": (90, 3),
        }
    )
    opened = []

    def client(**kwargs):
        opened.append(kwargs)
        return server

    monkeypatch.setattr("qdrant_client.QdrantClient", client)
    return SimpleNamespace(
        server=server, registry=registry, row=row, generations=generations, opened=opened
    )


@pytest.fixture
def run(capsys):
    """Run the command in this process; ``CliRunner`` output is lost under live logging."""

    def invoke(*args):
        code = 0
        try:
            cli.main(["repository", "collections", *args], standalone_mode=True)
        except SystemExit as exc:
            code = exc.code or 0
        captured = capsys.readouterr()
        text = captured.out + captured.err
        for secret in (KEY, "url-password", "url-token", "someone:"):
            assert secret not in text
        return code, text

    return invoke


def _statuses(text: str) -> dict:
    blocks = [block.splitlines() for block in text.split("\n\n")]
    return {b[0]: b[2].strip() for b in blocks if len(b) >= 3 and b[1].startswith("  ")}


def test_list_explains_every_collection_and_changes_nothing(machine, run):
    files = sorted(machine.generations.rglob("*"))
    before = dict(machine.server.stored)
    code, text = run("list")
    assert code == 0
    status = _statuses(text)
    assert set(status) == set(before)
    assert status[IN_SERVICE] == "keep: in service for demo"
    assert status[SUPERSEDED].startswith("keep: ") and "still on disk" in status[SUPERSEDED]
    assert status[PIN].startswith("keep: ") and "pinned" in status[PIN]
    assert status["configured"] == "keep: named by the semantic profile oss_high"
    assert status[RETIRED].startswith("candidate: ")
    assert status[RETIRED_2].startswith("candidate: ")
    # A record that names another creator, or a telling name alone, is no proof.
    old_plugin = "code-embeddings-python"
    for name in (COPIED, SAME_PATH_ELSEWHERE, OTHER_REPOSITORY, old_plugin, "someone-elses"):
        assert status[name].startswith("unknown: ")
    assert "named like an old plugin" in status[old_plugin]
    assert "11 collections, 525 points" in text and "10 points, vector size 4096" in text
    assert "Warning: other machines and projects may share this server" in text
    assert machine.server.stored == before and machine.server.deleted == []
    assert sorted(machine.generations.rglob("*")) == files
    assert machine.opened[0]["api_key"] == KEY


def test_delete_shows_the_plan_and_needs_yes(machine, run):
    code, text = run("delete", RETIRED)
    assert code == 1 and machine.server.deleted == []
    assert RETIRED in text and "40 points" in text and "--yes" in text
    assert "Warning: other machines" in text


def test_delete_removes_only_the_named_collections_and_reads_back(machine, run):
    code, text = run("delete", RETIRED, RETIRED_2, "--yes")
    assert code == 0
    assert machine.server.deleted == [RETIRED, RETIRED_2]
    assert f"- {RETIRED}: deleted (40 points)" in text
    assert "Remaining: 9 collections, 415 points" in text


@pytest.mark.parametrize("name", [IN_SERVICE, SUPERSEDED, PIN, "configured"])
def test_a_collection_in_use_is_refused_even_with_every_flag(machine, run, name):
    code, text = run("delete", RETIRED, name, "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == []
    assert f"{name} is kept" in text


@pytest.mark.parametrize(
    "name", [COPIED, OTHER_REPOSITORY, "code-embeddings-python", "someone-elses"]
)
def test_an_unknown_collection_needs_its_own_flag(machine, run, name):
    code, text = run("delete", name, "--yes")
    assert code == 1 and machine.server.deleted == []
    assert "--include-unknown" in text
    code, _text = run("delete", name, "--yes", "--include-unknown")
    assert code == 0 and machine.server.deleted == [name]


@pytest.mark.parametrize("pattern", ["*", "ci__*", "code-embeddings-"])
def test_patterns_and_partial_names_delete_nothing(machine, run, pattern):
    code, text = run("delete", pattern, RETIRED, "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == []
    assert "no collection named" in text


def _break_registry(machine):
    machine.registry.write_text("{")


def _lose_registry(machine):
    machine.registry.unlink()


def _damage_index(machine):
    (machine.generations / f"{OLD}.db").write_bytes(b"not a database" * 100)


def _lose_index(machine):
    (machine.generations / f"{LIVE}.db").unlink()


@pytest.mark.parametrize("harm", [_break_registry, _lose_registry, _damage_index, _lose_index])
def test_nothing_is_deleted_while_local_use_cannot_be_checked(machine, run, harm):
    harm(machine)
    code, text = run("delete", RETIRED, "someone-elses", "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == []
    assert "Not checked: " in text
    code, text = run("list")
    assert code == 0 and "Not checked: " in text


def test_a_second_registry_protects_its_collections(machine, run, tmp_path):
    index = tmp_path / "second" / ".mcp-index" / "current.db"
    _index(index, OTHER_REPOSITORY)
    second = tmp_path / "second.json"
    row = {"name": "second", "path": str(tmp_path / "second"), "index_path": str(index)}
    second.write_text(json.dumps({"another-repository": row}))
    args = ("delete", OTHER_REPOSITORY, "--yes", "--include-unknown", "--registry", str(second))
    code, text = run(*args)
    assert code == 1 and machine.server.deleted == []
    assert "in service for second" in text


def test_a_collection_taken_into_use_meanwhile_is_not_deleted(machine, run):
    def publish():
        _index(machine.generations / f"{'d' * 32}.db", RETIRED_2)

    machine.server.on_delete = publish
    code, text = run("delete", RETIRED, RETIRED_2, "someone-elses", "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert f"Stopped early: {RETIRED_2} is kept" in text
    assert f"- {RETIRED_2}: not attempted (70 points)" in text
    assert "- someone-elses: not attempted (90 points)" in text


def test_a_collection_that_is_still_written_is_not_deleted(machine, run):
    def write():
        machine.server.stored[RETIRED_2][0] += 1

    machine.server.on_delete = write
    code, text = run("delete", RETIRED, RETIRED_2, "--yes")
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert "no longer has 70 points" in text and "not attempted (71 points)" in text


def test_a_failure_half_way_stops_and_reports_what_the_server_holds(machine, run):
    error = RuntimeError(f"http://someone:url-password@qdrant.invalid {KEY}")
    machine.server.fail_on[RETIRED_2] = error
    code, text = run("delete", RETIRED, RETIRED_2, "someone-elses", "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert f"- {RETIRED}: deleted (40 points)" in text
    assert f"- {RETIRED_2}: still there (70 points)" in text
    assert "- someone-elses: not attempted (90 points)" in text
    assert "Not every named collection was deleted" in text


def test_an_unreadable_result_is_not_reported_as_success(machine, run):
    def disconnect():
        machine.server.list_error = ConnectionError(KEY)

    machine.server.on_delete = disconnect
    code, text = run("delete", RETIRED, "--yes")
    assert code == 1
    assert "The result is not known" in text and f"requested for: {RETIRED}" in text


@pytest.mark.parametrize(
    "variable, value, message",
    [
        ("QDRANT_URL", "", "No Qdrant server is configured"),
        ("QDRANT_USE_SERVER", "false", "No Qdrant server is configured"),
        ("QDRANT_API_KEY", "", "requires an API key"),
    ],
)
def test_an_incomplete_server_setup_opens_no_client(
    machine, run, monkeypatch, variable, value, message
):
    monkeypatch.setenv(variable, value)
    code, text = run("list")
    assert code == 1 and message in text and machine.opened == []


def _build(registry_path: Path, generation: str) -> str:
    """Stage and publish one generation as the indexer does; return its collection."""
    registry = RepositoryRegistry(registry_path)
    [active] = registry.get_all_repositories().values()
    repo_id = active.repository_id
    folder = Path(active.index_location) / "generations"
    folder.mkdir(parents=True, exist_ok=True)
    store = SQLiteStore(str(folder / f"{generation}.db"))
    try:
        staged = replace(active, index_path=Path(store.db_path), index_generation=generation)
        ctx = RepoContext(repo_id, store, active.path, "main", staged, staging=True)
        with patch("mcp_server.utils.semantic_indexer.SemanticIndexer") as indexer:
            indexers = SemanticIndexerRegistry(registry)
            with indexers.lease(repo_id, ctx=ctx):
                collection = _name(indexer.call_args.kwargs["lineage_id"], repo_id)
            indexers.shutdown()
        with store._get_connection() as connection:
            connection.execute(
                "INSERT INTO semantic_points (profile_id, chunk_id, point_id, collection) "
                "VALUES ('oss_high', 'chunk', 1, ?)",
                (collection,),
            )
    finally:
        store.close()
    registry.publish_generation(
        repo_id,
        generation=generation,
        index_path=staged.index_path,
        commit="commit",
        branch="main",
        profile=active.index_profile,
        expected_registration_id=active.registration_id,
        expected_generation=active.index_generation,
    )
    GitAwareIndexManager(registry, MagicMock())._prune_superseded_generations(
        folder, live_generation=generation, previous_index_path=active.index_path
    )
    return collection


@pytest.mark.parametrize(
    "copied, expected",
    [
        ("nothing", "candidate: created on this machine"),
        ("checkout", "unknown: "),
        ("checkout and registry", "unknown: "),
        # The documented limit: nothing is left that differs.
        ("the whole disk", "candidate: created on this machine"),
    ],
)
def test_only_the_machine_that_built_a_collection_calls_it_a_candidate(
    machine, run, monkeypatch, tmp_path, copied, expected
):
    """A copy prunes the copied generation too, while the original may still serve it."""
    monkeypatch.setenv("MCP_INDEX_GENERATION_RETENTION", "1")
    original, registry = tmp_path / "a" / "demo", tmp_path / "a" / "registry.json"
    original.mkdir(parents=True)
    RepositoryRegistry(registry).register_repository(str(original))
    collection = _build(registry, "1" * 32)
    machine.server.stored[collection] = [5, 4096]
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry))
    assert _statuses(run("list")[1])[collection] == "keep: in service for demo"

    if copied != "nothing":
        copy, registry = tmp_path / "b" / "demo", tmp_path / "b" / "registry.json"
        shutil.copytree(original, copy)
        if copied == "checkout":
            RepositoryRegistry(registry).register_repository(str(copy))
        else:
            text = (tmp_path / "a" / "registry.json").read_text()
            registry.write_text(text.replace(str(original), str(copy)))
        if copied != "the whole disk":
            _set_machine(monkeypatch, tmp_path, "b" * 32)
        monkeypatch.setenv("MCP_REPO_REGISTRY", str(registry))
    for generation in ("2" * 32, "3" * 32):
        _build(registry, generation)

    generations = registry.parent / "demo" / ".mcp-index" / "generations"
    assert not (generations / f"{'1' * 32}.db").exists()
    assert _statuses(run("list")[1])[collection].startswith(expected)
    code, _text = run("delete", collection, "--yes")
    assert (code == 0) == expected.startswith("candidate")
    assert machine.server.deleted == ([collection] if code == 0 else [])


def test_the_creator_is_recorded_only_for_a_new_staged_namespace(tmp_path, monkeypatch):
    info = SimpleNamespace(registration_id=REGISTRATION)
    create = SemanticIndexerRegistry._create_root
    _set_machine(monkeypatch, tmp_path, "0" * 32)
    create(tmp_path / "staged", info, staging=True)
    record = tmp_path / "staged" / VECTOR_CREATOR_FILE
    assert record.read_text().strip() == vector_creator(REGISTRATION)
    assert "0" * 32 not in record.read_text()

    # Opened again, or first made for reading: the vectors may come from elsewhere.
    record.unlink()
    create(tmp_path / "staged", info, staging=True)
    create(tmp_path / "live", info, staging=False)
    _set_machine(monkeypatch, tmp_path, "uninitialized")
    create(tmp_path / "no-machine-id", info, staging=True)
    assert vector_creator(REGISTRATION) is None
    assert sorted(path.name for path in tmp_path.rglob(VECTOR_CREATOR_FILE)) == []
    assert (tmp_path / "live").is_dir() and (tmp_path / "no-machine-id").is_dir()


def _listed(index: Path) -> list:
    with closing(sqlite3.connect(index)) as connection:
        return [r[0] for r in connection.execute("SELECT collection FROM pending_vector_deletions")]


def test_a_listed_deletion_is_no_use_but_every_real_use_still_counts(machine, run, tmp_path):
    """The list of vectors to delete names a collection the index has left, or its own."""
    live = machine.generations / f"{LIVE}.db"
    live.unlink()
    # Its own collection is being worked off and has no other row left. Its folder says so.
    listed = (IN_SERVICE, SUPERSEDED, RETIRED, OTHER_REPOSITORY, COPIED)
    _index(live, listed=listed)
    (live.with_suffix(".semantic") / LIVE / LIVE_NS).mkdir(parents=True)
    second_index = tmp_path / "second" / ".mcp-index" / "current.db"
    _index(second_index, OTHER_REPOSITORY)
    rows = json.loads(machine.registry.read_text())
    rows["another"] = {
        "name": "second",
        "path": str(tmp_path / "second"),
        "index_path": str(second_index),
    }
    machine.registry.write_text(json.dumps(rows))

    status = _statuses(run("list")[1])
    assert status[IN_SERVICE] == "keep: in service for demo"
    assert "still on disk" in status[SUPERSEDED]  # A rollback would search it again.
    assert status[OTHER_REPOSITORY] == "keep: in service for second"
    assert status[RETIRED].startswith("candidate: ")
    assert status[COPIED].startswith("unknown: the index of demo used it and has replaced it")
    for name in (IN_SERVICE, SUPERSEDED, OTHER_REPOSITORY):
        code, text = run("delete", name, "--yes", "--include-unknown")
        assert code == 1 and f"{name} is kept" in text
    assert machine.server.deleted == []

    code, _text = run("delete", RETIRED, "--yes")
    assert code == 0 and machine.server.deleted == [RETIRED]
    assert sorted(_listed(live)) == sorted(set(listed) - {RETIRED})


def test_an_earlier_index_outside_the_generations_is_named_with_the_step(machine, run):
    earlier = machine.generations.parent / "current.db"
    _index(earlier, RETIRED)
    status = _statuses(run("list")[1])[RETIRED]
    assert status.startswith("keep: the earlier index") and str(earlier) in status
    assert "If you will not go back to that index" in status
    code, text = run("delete", RETIRED, "--yes", "--include-unknown")
    assert code == 1 and str(earlier) in text and machine.server.deleted == []


def test_a_busy_index_keeps_its_list_and_the_deletion_still_succeeds(machine, run, monkeypatch):
    live = machine.generations / f"{LIVE}.db"
    live.unlink()
    _index(live, IN_SERVICE, listed=(RETIRED,))
    monkeypatch.setattr(lock_registry, "acquire", MagicMock(side_effect=TimeoutError))
    code, text = run("delete", RETIRED, "--yes")
    assert code == 0 and machine.server.deleted == [RETIRED]
    assert "still lists the deleted vectors" in text and _listed(live) == [RETIRED]


@pytest.fixture
def deployed(runtime, monkeypatch, tmp_path):  # noqa: F811
    """A repository indexed by the real builds into a stand-in for a Qdrant server."""
    memory = QdrantClient(":memory:")
    server = MagicMock(wraps=memory)
    server.close = lambda: None
    monkeypatch.setattr("mcp_server.utils.semantic_indexer.QdrantClient", lambda **_: server)
    monkeypatch.setattr("qdrant_client.QdrantClient", lambda **_: server)
    # The grammars stay where they are; the registry in the home folder must not be read.
    monkeypatch.setenv("XDG_CACHE_HOME", os.getenv("XDG_CACHE_HOME") or str(Path.home() / ".cache"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MCP_REPO_REGISTRY", str(tmp_path / "registry.json"))
    monkeypatch.delenv("QDRANT_USE_SERVER", raising=False)
    monkeypatch.delenv("MCP_INDEX_GENERATION_RETENTION", raising=False)
    _set_machine(monkeypatch, tmp_path, "0" * 32)
    repo, registry, repo_id, _store, manager = runtime
    for number in range(8):  # So that one changed file stays an incremental update.
        (repo / f"pad{number}.py").write_text(f"def pad{number}():\n    return {number}\n")
    _commit_all(repo, "padding")
    _ctx, settings = _build_semantic_fixture(runtime, monkeypatch)
    monkeypatch.setattr("mcp_server.cli.collection_commands.get_settings", lambda: settings)
    monkeypatch.setenv("QDRANT_URL", "http://qdrant.invalid:6333")
    monkeypatch.setenv("QDRANT_API_KEY", KEY)

    def index_path() -> Path:
        return Path(registry.get(repo_id).index_path)

    def collection() -> str:
        with closing(sqlite3.connect(index_path())) as connection:
            [(name,)] = connection.execute("SELECT DISTINCT collection FROM semantic_points")
        return name

    def sync(action, **options) -> str:
        result = manager.sync_repository_index(repo_id, **options)
        assert result.action == action, result.error
        assert result.semantic_incomplete is None
        return collection()

    def commit_three_times() -> None:
        for number in range(3):
            with (repo / "hello.py").open("a") as source:
                source.write(f"# change {number}\n")
            _commit_all(repo, f"change {number}")
            sync("incremental_update")

    first = sync("full_index", force_full=True)
    yield SimpleNamespace(
        manager=manager,
        repo_id=repo_id,
        name=registry.get(repo_id).name,
        index_path=index_path,
        sync=sync,
        collection=collection,
        commit_three_times=commit_three_times,
        first=first,
        names=lambda: {item.name for item in memory.get_collections().collections},
    )
    memory.close()


def _make_old(index: Path, *, marked: bool) -> None:
    """Turn a new index into one that chunker 7 wrote; 1.6.0 left no creation mark either."""
    with closing(sqlite3.connect(index)) as connection, connection:
        changed = connection.execute(
            "UPDATE index_config SET config_value='treesitter_chunk_id_v7' "
            "WHERE config_key='chunk_identity_scheme'"
        )
        assert changed.rowcount == 1
    [mark] = index.with_suffix(".semantic").glob(f"*/*/{VECTOR_CREATOR_FILE}")
    if not marked:
        mark.unlink()


@pytest.mark.parametrize("marked", [True, False], ids=["chunker-7", "release-1.6.0"])
def test_the_collection_of_an_older_chunker_can_be_deleted(deployed, run, marked):
    old = deployed.first
    _make_old(deployed.index_path(), marked=marked)
    assert deployed.sync("full_index") != old
    deployed.commit_three_times()

    # The upgrade kept a copy of the old index, which nothing else ever removes.
    copies = deployed.index_path().parent.glob("quarantine/*")
    [copy] = [path for path in copies if path.name.endswith("Z")]
    status = _statuses(run("list")[1])
    assert status[old].startswith("keep: the quarantined copy") and str(copy) in status[old]
    code, text = run("delete", old, "--yes", "--include-unknown")
    assert code == 1 and str(copy) in text and old in deployed.names()
    assert copy.exists()

    copy.unlink()
    replaced = f"unknown: the index of {deployed.name} used it and has replaced it"
    expected = "candidate: " if marked else replaced
    assert _statuses(run("list")[1])[old].startswith(expected)
    code, _text = run("delete", old, "--yes")
    if not marked:
        assert code == 1 and old in deployed.names()
        code, _text = run("delete", old, "--yes", "--include-unknown")
    assert code == 0 and old not in deployed.names()
    assert old not in _listed(deployed.index_path())
    assert run("delete", deployed.collection(), "--yes", "--include-unknown")[0] == 1
    deployed.commit_three_times()


def test_the_collection_left_by_a_forced_rebuild_can_be_deleted(deployed, run):
    old = deployed.first
    assert deployed.sync("full_index", force_full=True) != old
    # The previous generation is still there for a rollback.
    code, text = run("delete", old, "--yes", "--include-unknown")
    assert code == 1 and "still on disk" in text and old in deployed.names()

    deployed.commit_three_times()
    assert old in _listed(deployed.index_path())
    assert _statuses(run("list")[1])[old].startswith("candidate: ")
    code, _text = run("delete", old, "--yes")
    assert code == 0 and old not in deployed.names()
    assert old not in _listed(deployed.index_path())


def test_a_failed_rebuild_leaves_the_collection_in_service(deployed, run, monkeypatch):
    def fail(stage):
        if stage == "before_provenance":
            raise RuntimeError("synthetic failure")

    with monkeypatch.context() as patched:
        patched.setattr(deployed.manager, "_rebuild_checkpoint", fail)
        result = deployed.manager.sync_repository_index(deployed.repo_id, force_full=True)
        assert result.action == "failed"
    assert deployed.collection() == deployed.first
    code, text = run("delete", deployed.first, "--yes", "--include-unknown")
    assert code == 1 and "in service for" in text and deployed.first in deployed.names()
