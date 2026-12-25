"""A Python scoped mutation must name a real target in the admitted commit."""

import sqlite3

from mcp_server import open_client
from tests.fixtures.multi_repo import boot_test_server, build_temp_repo


def test_invalid_scope_never_stages_or_refreshes_a_generation(tmp_path, monkeypatch):
    path, repo_id = build_temp_repo(
        tmp_path, "scope", seed_files={"a.py": "def token(): pass\n", ".gitignore": "ignored/\n"}
    )
    with (
        boot_test_server(tmp_path, [path]),
        open_client(workspace_root=path, registry_path=tmp_path / "registry.json") as client,
    ):
        resolver = client.repo_resolver
        info = resolver._registry.get(repo_id)

        def never_stage(*args, **kwargs):
            raise AssertionError("invalid path entered mutation")

        monkeypatch.setattr(resolver, "mutate", never_stage)
        (path / "ignored").mkdir()
        (path / "ignored" / "new.py").write_text("pass\n")
        (tmp_path / "other.py").write_text("pass\n")
        monkeypatch.chdir(tmp_path)
        for target in ["typo.py", "ignored/new.py", "ignored", tmp_path / "other.py"]:
            reply = client.reindex(repository=repo_id, path=target)
            assert not reply.mutation_performed
            assert reply.mode is None and reply.message
        assert resolver._registry.get(repo_id).index_generation == info.index_generation


def test_relative_target_restores_absent_row_from_outside_repository(tmp_path, monkeypatch):
    path, repo_id = build_temp_repo(
        tmp_path,
        "scope",
        seed_files={"a.py": "def absent_symbol(): pass\n", "keep.py": "def existing(): pass\n"},
    )
    with (
        boot_test_server(tmp_path, [path]),
        open_client(workspace_root=path, registry_path=tmp_path / "registry.json") as client,
    ):
        info = client.repo_resolver._registry.get(repo_id)
        store = client.repo_resolver.resolve_ready(repo_id).sqlite_store
        row = store.get_file(str(path / "a.py"))
        assert store.remove_file("a.py", row["repository_id"])
        with sqlite3.connect(info.index_path) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM files WHERE relative_path='a.py'").fetchone()[0]
                == 0
            )
        monkeypatch.chdir(tmp_path)
        result = client.reindex(path="a.py")
        assert result.mutation_performed and result.mode == "file"
        assert result.indexed_files == 1
        new = client.repo_resolver._registry.get(repo_id)
        assert new.index_generation != info.index_generation
        with sqlite3.connect(new.index_path) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM files WHERE relative_path='a.py'").fetchone()[0]
                == 1
            )


def test_uncommitted_alias_and_unsupported_file_never_enter_writer(tmp_path, monkeypatch):
    path, repo_id = build_temp_repo(
        tmp_path,
        "scope",
        seed_files={
            "a.py": "def present(): pass\n",
            "other.unknownsuffix": "no registered owner",
            ".gitignore": "aliasdir\n",
        },
    )
    (path / "aliasdir").symlink_to(".", target_is_directory=True)
    with (
        boot_test_server(tmp_path, [path]),
        open_client(workspace_root=path, registry_path=tmp_path / "registry.json") as client,
    ):
        resolver = client.repo_resolver
        before = resolver._registry.get(repo_id)
        assert resolver.classify(repo_id).ready

        def never_stage(*args, **kwargs):
            raise AssertionError("unadmitted file entered mutation")

        monkeypatch.setattr(resolver, "mutate", never_stage)
        for target in ["aliasdir", "aliasdir/a.py", "other.unknownsuffix"]:
            reply = client.reindex(repository=repo_id, path=target)
            assert not reply.mutation_performed and reply.mode is None
            assert resolver.classify(repo_id).ready
            assert resolver._registry.get(repo_id).index_generation == before.index_generation
