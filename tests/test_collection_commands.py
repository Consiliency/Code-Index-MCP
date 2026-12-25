"""`mcp-index repository collections`: listing and retiring Qdrant collections.

The Qdrant client is a stand-in; no test contacts a server.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mcp_server.artifacts.semantic_namespace import SemanticNamespaceResolver
from mcp_server.cli import cli
from mcp_server.storage.git_index_manager import GitAwareIndexManager

REPO_ID = "0123456789abcdef"
KEY = "synthetic-key-value"
LIVE, OLD, PINNED = "a" * 32, "b" * 32, "c" * 32
LIVE_NS, OLD_NS, PINNED_NS, RETIRED_NS = "1" * 32, "2" * 32, "3" * 32, "4" * 32


def _name(namespace: str, repo_id: str = REPO_ID) -> str:
    return SemanticNamespaceResolver().resolve_collection_name(repo_id, "oss_high", namespace)


IN_SERVICE, SUPERSEDED, PIN, RETIRED = map(_name, (LIVE_NS, OLD_NS, PINNED_NS, RETIRED_NS))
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


def _index(path: Path, *collections: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE semantic_points (collection TEXT)")
        connection.executemany(
            "INSERT INTO semantic_points VALUES (?)", [(c,) for c in collections]
        )
        connection.commit()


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
    (generations / "retired-vector-namespaces.txt").write_text(RETIRED_NS + "\n")
    registry = tmp_path / "registry.json"
    row = {
        "name": "demo",
        "path": str(repo),
        "index_path": str(generations / f"{LIVE}.db"),
        "index_location": str(repo / ".mcp-index"),
        "index_generation": LIVE,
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
            SAME_PATH_ELSEWHERE: (50, 4096),
            OTHER_REPOSITORY: (60, 4096),
            "configured": (0, 4096),
            "code-embeddings-python": (70, 1024),
            "code-embeddings-go": (80, 768),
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
    assert status["code-embeddings-python"].startswith("candidate: written by an old plugin")
    # The right name with another vector size is not evidence enough.
    for name in (SAME_PATH_ELSEWHERE, OTHER_REPOSITORY, "code-embeddings-go", "someone-elses"):
        assert status[name].startswith("unknown: ")
    assert "10 collections, 450 points" in text and "10 points, vector size 4096" in text
    assert "'unknown' does not mean unused" in text
    assert machine.server.stored == before and machine.server.deleted == []
    assert sorted(machine.generations.rglob("*")) == files
    assert machine.opened[0]["api_key"] == KEY


def test_delete_shows_the_plan_and_needs_yes(machine, run):
    code, text = run("delete", RETIRED)
    assert code == 1 and machine.server.deleted == []
    assert RETIRED in text and "40 points" in text and "--yes" in text


def test_delete_removes_only_the_named_collections_and_reads_back(machine, run):
    code, text = run("delete", RETIRED, "code-embeddings-python", "--yes")
    assert code == 0
    assert machine.server.deleted == [RETIRED, "code-embeddings-python"]
    assert f"- {RETIRED}: deleted (40 points)" in text
    assert "Remaining: 8 collections, 340 points" in text


@pytest.mark.parametrize("name", [IN_SERVICE, SUPERSEDED, PIN, "configured"])
def test_a_collection_in_use_is_refused_even_with_every_flag(machine, run, name):
    code, text = run("delete", RETIRED, name, "--yes", "--include-unknown")
    assert code == 1 and machine.server.deleted == []
    assert f"{name} is in use" in text


@pytest.mark.parametrize("name", [SAME_PATH_ELSEWHERE, OTHER_REPOSITORY, "someone-elses"])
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
        _index(machine.generations / f"{'d' * 32}.db", "code-embeddings-python")

    machine.server.on_delete = publish
    code, text = run(
        "delete", RETIRED, "code-embeddings-python", "someone-elses", "--yes", "--include-unknown"
    )
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert "Stopped early: code-embeddings-python is in use" in text
    assert "- code-embeddings-python: not attempted (70 points)" in text
    assert "- someone-elses: not attempted (90 points)" in text


def test_a_collection_that_is_still_written_is_not_deleted(machine, run):
    def write():
        machine.server.stored["code-embeddings-python"][0] += 1

    machine.server.on_delete = write
    code, text = run("delete", RETIRED, "code-embeddings-python", "--yes")
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert "no longer has 70 points" in text and "not attempted (71 points)" in text


def test_a_failure_half_way_stops_and_reports_what_the_server_holds(machine, run):
    error = RuntimeError(f"http://someone:url-password@qdrant.invalid {KEY}")
    machine.server.fail_on["code-embeddings-python"] = error
    code, text = run(
        "delete", RETIRED, "code-embeddings-python", "someone-elses", "--yes", "--include-unknown"
    )
    assert code == 1 and machine.server.deleted == [RETIRED]
    assert f"- {RETIRED}: deleted (40 points)" in text
    assert "- code-embeddings-python: still there (70 points)" in text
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


def test_a_pruned_generation_makes_its_collection_a_candidate(machine, run, monkeypatch):
    """Retention removes the only local reference, so it must leave the proof of origin."""
    monkeypatch.setenv("MCP_INDEX_GENERATION_RETENTION", "1")
    folder = machine.generations
    removed, namespace = "e" * 32, "7" * 32
    _index(folder / f"{removed}.db", _name(namespace))
    (folder / f"{removed}.semantic" / removed / namespace).mkdir(parents=True)
    machine.server.stored[_name(namespace)] = [5, 4096]
    entry = {"state": "published", "recorded_at": 1.0, "last_live_at": 1.0}
    history = {"version": 2, "generations": {removed: entry, OLD: {**entry, "last_live_at": 2.0}}}
    (folder / "generation-history.json").write_text(json.dumps(history))
    assert _statuses(run("list")[1])[_name(namespace)].startswith("keep: ")

    registry = MagicMock()
    registry.get_all_repositories.return_value = {
        REPO_ID: MagicMock(index_path=machine.row["index_path"])
    }
    manager = GitAwareIndexManager(registry, MagicMock())
    assert manager._prune_superseded_generations(folder, live_generation=LIVE) == [removed]

    assert _statuses(run("list")[1])[_name(namespace)].startswith("candidate: ")
