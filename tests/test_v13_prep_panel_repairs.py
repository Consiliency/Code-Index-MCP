"""Counterexamples from the independent four-seat PREP review."""

import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from mcp_server import gateway
from mcp_server.artifacts.artifact_download import IndexArtifactDownloader
from mcp_server.artifacts.artifact_upload import IndexArtifactUploader
from mcp_server.artifacts.attestation import AttestationError, attest
from mcp_server.cli.tool_handlers import handle_reindex
from mcp_server.core.repo_resolver import RepoResolver
from mcp_server.storage.git_index_manager import IndexSyncResult
from mcp_server.storage.sqlite_store import SQLiteStore
from mcp_server.storage.store_registry import StoreRegistry
from mcp_server.watcher_multi_repo import MultiRepositoryHandler
from tests.test_v13_data_storage import runtime
from tests.test_v13_prep_repairs import artifact_payload


@pytest.mark.parametrize("boundary", ["admission", "publication"])
def test_losing_generation_writer_cannot_poison_new_registration(runtime, monkeypatch, boundary):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    replacement = []

    def replace_registration():
        assert registry.unregister_repository(repo_id)
        assert registry.register_repository(str(repo)) == repo_id
        replacement.append(registry.get(repo_id))

    if boundary == "admission":
        original = registry.begin_generation_mutation

        def begin(*args, **kwargs):
            replace_registration()
            return original(*args, **kwargs)

        monkeypatch.setattr(registry, "begin_generation_mutation", begin)
    else:

        def checkpoint(stage):
            if stage == "before_provenance":
                replace_registration()

        monkeypatch.setattr(manager, "_rebuild_checkpoint", checkpoint)
    result = manager.rebuild_repository_index(repo_id)
    assert result.action == "failed"
    assert replacement
    after = registry.get(repo_id)
    assert after.registration_id == replacement[0].registration_id
    assert after.staleness_reason == replacement[0].staleness_reason
    assert after.last_sync_error == replacement[0].last_sync_error


@pytest.mark.parametrize("fail_stage", [False, True])
@pytest.mark.parametrize("replacement_kind", ["registration", "generation"])
def test_stale_rebuild_retirement_preserves_replacement_resources(
    runtime, monkeypatch, fail_stage, replacement_kind
):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    manager._resolve_ctx(repo_id)
    replacement = []
    dispatcher = manager.dispatcher
    plugin_eviction = MagicMock()
    monkeypatch.setattr(dispatcher._plugin_set_registry, "evict", plugin_eviction)

    def replace_before_retirement(stage):
        if stage != "before_replacement":
            return
        if replacement_kind == "registration":
            registry.unregister_repository(repo_id)
            registry.register_repository(str(repo))
        else:
            registry.update_indexed_commit(
                repo_id, registry.get(repo_id).last_indexed_commit, branch="main"
            )
        ctx = manager._resolve_ctx(repo_id)
        graph = object()
        key = dispatcher._graph_key(ctx)
        dispatcher._graph_state[key] = graph
        dispatcher._file_cache[str(repo / "hello.py")] = (1, 2, "replacement")
        replacement.append((ctx, key, graph))
        if fail_stage:
            raise RuntimeError("synthetic stage failure")

    monkeypatch.setattr(manager, "_rebuild_checkpoint", replace_before_retirement)
    assert manager.rebuild_repository_index(repo_id).action == "failed"
    ctx, key, graph = replacement[0]
    assert manager.store_registry.get(repo_id) is ctx.sqlite_store
    with ctx.sqlite_store._get_connection() as connection:
        assert connection.execute("SELECT 1").fetchone()[0] == 1
    assert dispatcher._graph_state[key] is graph
    assert dispatcher._file_cache[str(repo / "hello.py")][2] == "replacement"
    plugin_eviction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_operation", [False, True])
@pytest.mark.parametrize(
    "endpoint,operation,arguments,value",
    [
        ("get_symbol_dependencies", "find_symbol_dependencies", {"symbol": "hello"}, []),
        ("get_symbol_dependents", "find_symbol_dependents", {"symbol": "hello"}, []),
        ("get_code_hotspots", "get_code_hotspots", {}, []),
        ("get_context_for_symbols", "get_context_for_symbols", {"symbols": ["hello"]}, None),
        ("graph_search", "graph_search", {"q": "hello"}, []),
        ("get_graph_status", "get_runtime_feature_status", {}, {}),
        ("initialize_graph", "_ensure_graph_initialized", {"file_paths": []}, False),
    ],
)
async def test_graph_http_refuses_generation_transition(
    runtime, monkeypatch, endpoint, operation, arguments, value, fail_operation
):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    ctx = manager._resolve_ctx(repo_id)
    resolver = RepoResolver(registry, manager.store_registry)
    mocked = MagicMock()

    def publish_during_query(*args, **kwargs):
        assert manager.rebuild_repository_index(repo_id).action == "full_index"
        assert registry.get(repo_id).index_generation != ctx.registry_entry.index_generation
        if fail_operation:
            raise RuntimeError("synthetic retired resource")
        return value

    getattr(mocked, operation).side_effect = publish_during_query
    monkeypatch.setattr(gateway, "dispatcher", mocked)
    monkeypatch.setattr(gateway, "repo_resolver", resolver)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda request: ctx)
    with pytest.raises(gateway.HTTPException) as error:
        await getattr(gateway, endpoint)(request=MagicMock(), **arguments)
    assert error.value.status_code == 503
    assert error.value.detail["code"] == "index_unavailable"
    assert error.value.detail["safe_fallback"] == "native_search"


@pytest.mark.parametrize("operation", ["add", "modify", "delete", "rename_in", "rename_out"])
def test_incremental_sync_respects_committed_exclusions(runtime, operation):
    repo, registry, repo_id, _store, manager = runtime
    excluded = repo / "generated_pb2.py"
    included = repo / "ordinary.py"
    for index in range(12):
        (repo / f"stable{index}.py").write_text(f"stable_value_{index} = {index}\n")
    if operation in {"modify", "delete", "rename_in"}:
        excluded.write_text("excluded_sentinel = 1\n")
    if operation == "rename_out":
        included.write_text("excluded_sentinel = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Synthetic incremental baseline"], cwd=repo, check=True)
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    if operation in {"add", "modify"}:
        excluded.write_text("excluded_sentinel = 2\n")
    elif operation == "delete":
        excluded.unlink()
    elif operation == "rename_in":
        excluded.rename(included)
    else:
        included.rename(excluded)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "Synthetic excluded change"], cwd=repo, check=True)
    result = manager.sync_repository_index(repo_id)
    assert result.action == "incremental_update", result.error
    assert registry.get(repo_id).staleness_reason is None
    store = manager._resolve_ctx(repo_id).sqlite_store
    assert bool(store.search_code_fts("excluded_sentinel")) == (operation == "rename_in")
    with store._get_connection() as connection:
        assert connection.execute("SELECT count(*) FROM fts_code").fetchone()[0] > 0
        assert not connection.execute(
            "SELECT fts_code.file_id FROM fts_code LEFT JOIN files "
            "ON files.id = fts_code.file_id WHERE files.id IS NULL"
        ).fetchall()


@pytest.mark.asyncio
async def test_health_failure_does_not_return_exception_text(monkeypatch):
    marker = "synthetic-private-exception-marker"
    monkeypatch.setattr(
        gateway,
        "health_checker",
        SimpleNamespace(get_overall_health=AsyncMock(side_effect=RuntimeError(marker))),
    )
    assert marker not in json.dumps(await gateway.detailed_health_check())


def test_multi_repository_handler_does_not_start_unused_thread(tmp_path):
    before = set(threading.enumerate())
    parent = SimpleNamespace(dispatcher=SimpleNamespace(), query_cache=None, path_resolver=None)
    handler = MultiRepositoryHandler("synthetic", tmp_path, parent, ctx=None)
    try:
        assert set(threading.enumerate()) == before
    finally:
        inner = getattr(handler, "_inner_handler", None)
        if inner is not None:
            inner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovering", [False, True])
async def test_full_generation_task_request_never_runs_synchronously(
    runtime, monkeypatch, recovering
):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    if recovering:
        registry.update_staleness_reason(repo_id, "partial_index_failure")
    stores = StoreRegistry.for_registry(registry)
    resolver = RepoResolver(registry, stores)
    rebuild = MagicMock(
        return_value=IndexSyncResult(
            action="full_index", commit=registry.get(repo_id).last_indexed_commit, files_processed=1
        )
    )
    monkeypatch.setattr(manager, "rebuild_repository_index", rebuild)
    experimental = SimpleNamespace(is_task=True, run_task=AsyncMock())
    try:
        result = await handle_reindex(
            arguments={"repository": repo_id},
            dispatcher=manager.dispatcher,
            repo_resolver=resolver,
            git_index_manager=manager,
            request_experimental=experimental,
            task_registry=MagicMock(),
        )
        rebuild.assert_not_called()
        assert json.loads(result[0].text)["code"] == "task_scope_unsupported"
    finally:
        stores.shutdown()


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_post_publication_trace_failure_preserves_committed_success(
    runtime, monkeypatch, error_type
):
    _repo, registry, repo_id, _store, manager = runtime
    original = manager._write_force_full_exit_trace
    entered = []

    def fail_final_trace(info, update):
        if update.get("stage") == "force_full_completed":
            entered.append(True)
            raise error_type("synthetic trace write failure")
        return original(info, update)

    monkeypatch.setattr(manager, "_write_force_full_exit_trace", fail_final_trace)
    result = manager.sync_repository_index(repo_id, force_full=True)
    assert entered
    assert result.action == "full_index", result.error
    assert registry.get(repo_id).staleness_reason is None


@pytest.mark.parametrize("name", ["unexpected.txt", "nested/index.tar.gz", "../index.tar.gz"])
def test_untrusted_zip_rejects_unexpected_paths_before_extraction(tmp_path, name):
    with zipfile.ZipFile(tmp_path / "artifact.zip", "w") as archive:
        archive.writestr("artifact-metadata.json", "{}")
        archive.writestr(name, "synthetic")
    before = set(tmp_path.iterdir())
    with pytest.raises(ValueError):
        IndexArtifactDownloader(repo="synthetic/example")._extract_actions_artifact_zip(tmp_path)
    assert set(tmp_path.iterdir()) == before


def test_stable_container_tags_are_not_published_in_build_job():
    repo = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((repo / ".github/workflows/release-automation.yml").read_text())
    build = workflow["jobs"]["build-release"]
    step = next(step for step in build["steps"] if step.get("id") == "build-and-push")
    assert "latest" not in step["with"]["tags"]
    assert "inputs.version" not in step["with"]["tags"]
    assert "github.run_id" in step["with"]["tags"]


@pytest.mark.parametrize("damage", ["duplicate", "special", "expanded", "compressed", "extra"])
def test_actions_zip_preflight_rejects_bad_envelopes_without_writes(tmp_path, monkeypatch, damage):
    import mcp_server.artifacts.artifact_download as download

    with zipfile.ZipFile(tmp_path / "artifact.zip", "w") as archive:
        archive.writestr("artifact-metadata.json", "{}")
        member = zipfile.ZipInfo("index.tar.gz")
        if damage == "special":
            member.create_system = 3
            member.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(member, b"synthetic")
        if damage == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr("artifact-metadata.json", "other")
        if damage == "extra":
            archive.writestr("unexpected.txt", "other")
    if damage == "expanded":
        monkeypatch.setattr(download, "MAX_ACTIONS_PAYLOAD_BYTES", 4)
    if damage == "compressed":
        monkeypatch.setattr(download, "MAX_ACTIONS_ZIP_BYTES", 4)
    with pytest.raises(ValueError):
        IndexArtifactDownloader(repo="synthetic/example")._extract_actions_artifact_zip(tmp_path)
    assert {path.name for path in tmp_path.iterdir()} == {"artifact.zip"}


def test_actions_zip_accepts_exact_flat_payload(tmp_path):
    contents = {
        "index.tar.gz": b"synthetic archive",
        "artifact-metadata.json": b"{}",
        "artifact-metadata.json.attestation.jsonl": b"synthetic signature",
        "index.tar.gz.sha256": b"synthetic checksum",
    }
    with zipfile.ZipFile(tmp_path / "artifact.zip", "w") as archive:
        for name, payload in contents.items():
            archive.writestr(name, payload)
    IndexArtifactDownloader(repo="synthetic/example")._extract_actions_artifact_zip(tmp_path)
    assert all((tmp_path / name).read_bytes() == value for name, value in contents.items())


@pytest.mark.parametrize("failure", ["size", "timeout", "exit"])
def test_actions_download_bounds_and_reaps_child(tmp_path, monkeypatch, failure):
    import mcp_server.artifacts.artifact_download as download

    processes = []
    popen = subprocess.Popen
    script = "import os,time; os.write(1,b'x'*64); time.sleep(30)"
    if failure == "exit":
        script = "raise SystemExit(7)"

    def child(command, **kwargs):
        assert command[:2] == ["gh", "api"]
        process = popen([sys.executable, "-c", script], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(download.subprocess, "Popen", child)
    monkeypatch.setattr(download, "MAX_ACTIONS_ZIP_BYTES", 4)
    if failure == "timeout":
        monkeypatch.setattr(download.select, "select", lambda *args: ([], [], []))
    expected = {
        "size": ValueError,
        "timeout": subprocess.TimeoutExpired,
        "exit": subprocess.CalledProcessError,
    }[failure]
    with pytest.raises(expected):
        IndexArtifactDownloader(repo="synthetic/example").download_artifact(1, tmp_path / "out")
    assert len(processes) == 1
    assert processes[0].poll() is not None
    assert processes[0].stdout.closed


@pytest.mark.parametrize("damage", ["size", "duplicate", "nested", "count", "negative"])
def test_release_asset_preflight_refuses_before_download(tmp_path, monkeypatch, damage):
    import mcp_server.artifacts.artifact_download as download

    assets = [{"name": "index.tar.gz", "size": 12}, {"name": "artifact-metadata.json", "size": 2}]
    if damage == "size":
        assets[0]["size"] = 2**40
    elif damage == "duplicate":
        assets.append(dict(assets[0]))
    elif damage == "nested":
        assets[0]["name"] = "../index.tar.gz"
    elif damage == "negative":
        assets[0]["size"] = -1
    else:
        assets.extend({"name": f"extra{index}", "size": 0} for index in range(3))
    requests = []

    def response(command, target, limit, deadline):
        requests.append(command)
        assert command[:3] == ["gh", "release", "view"]
        assert limit == 1024**2
        target.write(json.dumps({"assets": assets}).encode())

    monkeypatch.setattr(download, "_download_bounded", response)
    with pytest.raises(ValueError):
        IndexArtifactDownloader(repo="synthetic/example").download_release_artifact(
            "index-fixture", tmp_path / "out"
        )
    assert len(requests) == 1
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("failure", ["metadata_size", "asset_size", "timeout"])
def test_release_stream_bounds_reap_processes(tmp_path, monkeypatch, failure):
    import mcp_server.artifacts.artifact_download as download

    popen = subprocess.Popen
    processes = []
    assets = [{"name": "index.tar.gz", "size": 1}, {"name": "artifact-metadata.json", "size": 1}]

    def child(command, **kwargs):
        if failure == "metadata_size":
            script = "import os,time; os.write(1,b'x'*(1024**2+1)); time.sleep(30)"
        elif command[:3] == ["gh", "release", "view"]:
            script = "import sys; sys.stdout.write(" + repr(json.dumps({"assets": assets})) + ")"
        else:
            script = "import os,time; os.write(1,b'x'*64); time.sleep(30)"
        process = popen([sys.executable, "-c", script], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(download.subprocess, "Popen", child)
    monkeypatch.setattr(download, "MAX_ACTIONS_PAYLOAD_BYTES", 32)
    if failure == "timeout":
        monkeypatch.setattr(download.select, "select", lambda *args: ([], [], []))
    with pytest.raises(subprocess.TimeoutExpired if failure == "timeout" else ValueError):
        IndexArtifactDownloader(repo="synthetic/example").download_release_artifact(
            "index-fixture", tmp_path / "out"
        )
    assert processes and all(process.poll() is not None for process in processes)
    assert all(process.stdout.closed for process in processes)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("failure", ["expansion", "members", "write"])
def test_authenticated_tar_bounds_and_cleans_fresh_output(
    artifact_payload, tmp_path, monkeypatch, failure
):
    import mcp_server.artifacts.artifact_download as download

    downloader, payload, _metadata, verified = artifact_payload
    output = tmp_path / "output"
    output.mkdir()
    sentinel = output / "existing"
    sentinel.write_text("untouched")
    if failure == "expansion":
        monkeypatch.setattr(download, "MAX_EXTRACTED_INDEX_BYTES", 4)
    elif failure == "members":
        monkeypatch.setattr(download, "MAX_INDEX_MEMBERS", 0)
    else:
        extract = tarfile.TarFile.extract

        def fail_after_write(self, *args, **kwargs):
            extract(self, *args, **kwargs)
            raise OSError("synthetic disk failure")

        monkeypatch.setattr(tarfile.TarFile, "extract", fail_after_write)
    with pytest.raises(OSError if failure == "write" else ValueError):
        downloader._restore_downloaded_payload(payload, output)
    assert verified
    assert list(output.iterdir()) == [sentinel]
    assert sentinel.read_text() == "untouched"


@pytest.mark.parametrize("name", ["current.db", "./current.db", "a/../current.db"])
def test_tar_duplicate_or_parent_paths_refuse_and_cleanup(
    artifact_payload, tmp_path, monkeypatch, name
):
    from mcp_server.artifacts.artifact_upload import _metadata_bytes

    downloader, payload, metadata, _verified = artifact_payload
    archive = payload / "index.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for path in ("current.db", name):
            member = tarfile.TarInfo(path)
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
    metadata["checksum"] = hashlib.sha256(archive.read_bytes()).hexdigest()
    subject = payload / "artifact-metadata.json"
    subject.write_bytes(_metadata_bytes(metadata))
    signed_digest = hashlib.sha256(subject.read_bytes()).hexdigest()

    def verify(command, **kwargs):
        assert command[:3] == ["gh", "attestation", "verify"]
        assert hashlib.sha256(Path(command[3]).read_bytes()).hexdigest() == signed_digest
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", verify)
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="Unsafe archive member"):
        downloader._restore_downloaded_payload(payload, output)
    assert not list(output.iterdir())


@pytest.mark.parametrize("metadata_name", ["artifact-metadata.json", "custom-prepared.json"])
def test_uploaded_release_is_discovered_authenticated_and_restored(
    artifact_payload, tmp_path, monkeypatch, metadata_name
):
    downloader, payload, metadata, verified = artifact_payload
    prepared = payload / metadata_name
    if metadata_name != "artifact-metadata.json":
        prepared.write_bytes((payload / "artifact-metadata.json").read_bytes())
        prepared.with_suffix(".json.attestation.jsonl").write_bytes(
            (payload / "artifact-metadata.json.attestation.jsonl").read_bytes()
        )
    verify = subprocess.run
    uploaded = {}
    release = {}

    def gh(args, **kwargs):
        if args[:3] == ["git", "merge-base", "--is-ancestor"]:
            assert args[3:] == [metadata["commit"], metadata["commit"]]
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:3] == ["gh", "attestation", "verify"]:
            return verify(args, **kwargs)
        if args == ["gh", "--version"]:
            return subprocess.CompletedProcess(args, 0, "gh synthetic", "")
        if args[:2] == ["gh", "release"]:
            if args[2] == "create":
                release.update(
                    tag_name=args[3],
                    created_at=metadata["timestamp"],
                    target_commitish=metadata["commit"],
                    draft="--draft" in args,
                )
            elif args[2] == "upload":
                uploaded.update(
                    {
                        Path(name).name: Path(name).read_bytes()
                        for name in args[args.index("--repo") + 2 :]
                    }
                )
                release["assets"] = [
                    {
                        "name": name,
                        "size": len(data),
                        "state": "uploaded",
                        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                    }
                    for name, data in uploaded.items()
                ]
            elif args[2] == "view":
                return subprocess.CompletedProcess(
                    args, 0, json.dumps({"assets": release["assets"]}), ""
                )
            elif args[2] == "edit":
                assert "--draft=false" in args
                release["draft"] = False
            else:
                pytest.fail("Unexpected release command")
        elif args[:2] == ["gh", "api"]:
            if args[2].endswith("/releases?per_page=100"):
                assert args[3:5] == ["--paginate", "--jq"]
                return subprocess.CompletedProcess(args, 0, json.dumps(release), "")
            if "/releases/tags/" in args[2]:
                assert release["draft"] is False
                return subprocess.CompletedProcess(args, 0, json.dumps(release), "")
            assert "--paginate" in args
            response = json.dumps(release) if args[2].endswith("/releases") else ""
            return subprocess.CompletedProcess(args, 0, response, "")
        else:
            pytest.fail("Unexpected external command")
        return subprocess.CompletedProcess(args, 0, "", "")

    def download(args, target, limit, deadline):
        if args[:3] == ["gh", "release", "download"]:
            assert args[3] == release["tag_name"]
            assert args[-2:] == ["--output", "-"]
            data = uploaded[args[args.index("--pattern") + 1]]
        else:
            data = gh(args).stdout.encode()
        assert len(data) <= limit
        target.write(data)

    monkeypatch.setattr("mcp_server.artifacts.artifact_download._download_bounded", download)
    monkeypatch.setattr(subprocess, "run", gh)
    IndexArtifactUploader(repo="synthetic/example").upload_prepared(
        payload / "index.tar.gz",
        prepared,
        repo_id="fixture",
        tracked_branch="main",
        commit=metadata["commit"],
    )
    result = downloader.download_latest(
        output_dir=tmp_path / "download",
        index_location=tmp_path / "installed",
        tracked_branch="main",
        target_commit=metadata["commit"],
    )
    assert result.artifact["artifact_backend"] == "github_release"
    assert (tmp_path / "installed/current.db").is_file()
    assert (tmp_path / "installed/artifact-metadata.json").read_bytes() == (
        payload / "artifact-metadata.json"
    ).read_bytes()
    assert len(verified) == 3


def test_nondefault_signer_ref_requires_exact_digest_before_cli(tmp_path, monkeypatch):
    metadata = tmp_path / "artifact-metadata.json"
    metadata.write_text("{}")
    metadata.with_suffix(".json.attestation.jsonl").write_text("synthetic bundle")
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "enforce")
    monkeypatch.setenv("MCP_ATTESTATION_SOURCE_REF", "refs/heads/synthetic")
    monkeypatch.delenv("MCP_ATTESTATION_SIGNER_DIGEST", raising=False)
    external = MagicMock()
    monkeypatch.setattr(subprocess, "run", external)
    with pytest.raises(AttestationError, match="exact signer digest"):
        attest(metadata, repo="synthetic/example")
    external.assert_not_called()


def test_installed_cli_prepares_once_and_uploads_only_matching_signed_identity(
    runtime, tmp_path, monkeypatch, capsys
):
    from click.testing import CliRunner

    from mcp_server.artifacts.artifact_upload import _metadata_bytes
    from mcp_server.artifacts.attestation import Attestation
    from mcp_server.cli.artifact_commands import artifact

    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "enforce")
    monkeypatch.setattr(
        "mcp_server.cli.artifact_commands._resolve_repository",
        lambda selector: registry.get(repo_id),
    )
    monkeypatch.setattr(
        "mcp_server.cli.artifact_commands.MultiRepositoryManager",
        lambda: SimpleNamespace(registry=registry, close=lambda: None),
    )
    monkeypatch.setattr(
        IndexArtifactUploader,
        "_detect_repository",
        lambda self, repo_path=None: "synthetic/example",
    )
    upload = MagicMock()
    signature = MagicMock(return_value=Attestation("", None, "", datetime.now(timezone.utc)))
    monkeypatch.setattr(IndexArtifactUploader, "upload_direct", upload)
    monkeypatch.setattr("mcp_server.artifacts.artifact_upload.attest", signature)
    metadata_path = tmp_path / "prepared-metadata.json"
    runner = CliRunner()
    result = runner.invoke(
        artifact,
        [
            "push",
            "--repository",
            repo_id,
            "--prepare-only",
            "--metadata-output",
            str(metadata_path),
        ],
    )
    assert result.exit_code == 0, result.output
    receipt = json.loads((result.output + capsys.readouterr().out).splitlines()[-1])
    assert receipt["uploaded"] is False
    assert receipt["sha256"] == hashlib.sha256(metadata_path.read_bytes()).hexdigest()
    archive = Path(receipt["archive"])
    assert receipt["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    upload.assert_not_called()
    signature.assert_not_called()
    before = metadata_path.read_bytes()
    repeated = runner.invoke(
        artifact,
        [
            "push",
            "--repository",
            repo_id,
            "--prepare-only",
            "--metadata-output",
            str(metadata_path),
        ],
    )
    assert repeated.exit_code != 0
    assert metadata_path.read_bytes() == before
    command = [
        "push",
        "--repository",
        repo_id,
        "--prepared-archive",
        str(archive),
        "--prepared-metadata",
        str(metadata_path),
    ]
    published = runner.invoke(artifact, command)
    assert published.exit_code == 0, published.output
    upload.assert_called_once()
    signature.assert_called_once_with(metadata_path, repo="synthetic/example")
    assert registry.get(repo_id).artifact_health == "published"
    assert json.loads(before)["index_generation"] == registry.get(repo_id).index_generation
    metadata = json.loads(before)
    metadata["repo_id"] = "other-repository"
    metadata_path.write_bytes(_metadata_bytes(metadata))
    refused = runner.invoke(artifact, command)
    assert refused.exit_code != 0
    assert "identity mismatch" in refused.output
    upload.assert_called_once()
    signature.assert_called_once()
    metadata = json.loads(before)
    metadata["artifact_manifest_v2"] = {**metadata["manifest_v2"], "repo_id": "other"}
    metadata_path.write_bytes(_metadata_bytes(metadata))
    refused_aliases = runner.invoke(artifact, command)
    assert refused_aliases.exit_code != 0
    assert "manifest_v2 aliases disagree" in refused_aliases.output
    upload.assert_called_once()
    signature.assert_called_once()
    metadata_path.write_bytes(before)
    registry.update_indexed_commit(
        repo_id, registry.get(repo_id).last_indexed_commit, branch="main"
    )
    assert registry.get(repo_id).index_generation != metadata["index_generation"]
    stale = runner.invoke(artifact, command)
    assert stale.exit_code != 0
    assert "index generation differs" in stale.output
    upload.assert_called_once()
    signature.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("outer_failure", [False, True])
async def test_component_health_failures_are_redacted(monkeypatch, outer_failure):
    from mcp_server.metrics.health_check import ComponentHealthChecker

    checker = ComponentHealthChecker()
    checker._checks.clear()
    marker = "synthetic-private-component-failure"
    checker.register_health_check("synthetic", AsyncMock(side_effect=RuntimeError(marker)))
    if outer_failure:
        monkeypatch.setattr(checker, "check_component", AsyncMock(side_effect=RuntimeError(marker)))
    try:
        results = await checker.check_all_components()
        assert len(results) == 1
        assert results[0].message == "Health check failed"
        assert marker not in repr(results)
    finally:
        checker.shutdown()


def test_full_only_skips_release_and_actions_delta_names(tmp_path, monkeypatch):
    downloader = IndexArtifactDownloader(repo="synthetic/example")
    full = {"id": 3, "name": "index-synthetic-main-abc-full"}
    monkeypatch.setattr(
        downloader,
        "list_artifacts",
        lambda: [
            {"id": 1, "name": "index-synthetic-main-abc-delta"},
            {"id": 2, "name": "mcp-index-delta-abc"},
            full,
        ],
    )
    selected = MagicMock()
    monkeypatch.setattr(downloader, "download_selected_artifact", selected)
    downloader.download_latest(output_dir=tmp_path, full_only=True)
    selected.assert_called_once_with(full, output_dir=tmp_path, backup=True)


def test_artifact_schema_tracks_current_sqlite_migrations(runtime, monkeypatch):
    from importlib import resources

    from mcp_server.storage.sqlite_store import SQLiteStore

    _repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    actual = IndexArtifactUploader(repo="synthetic/example")._get_schema_version(
        registry.get(repo_id).index_path
    )
    migrations = resources.files("mcp_server.storage").joinpath("migrations")
    packaged = {
        str(int(path.name.split("_")[0]))
        for path in migrations.iterdir()
        if path.name.endswith(".sql")
    }
    assert packaged == {str(version) for version in range(1, SQLiteStore.SCHEMA_VERSION + 1)}
    assert actual == str(SQLiteStore.SCHEMA_VERSION)
    monkeypatch.setenv("INDEX_SCHEMA_VERSION", actual)
    downloader = IndexArtifactDownloader(repo="synthetic/example")
    metadata = {"compatibility": {"schema_version": actual, "embedding_model": None}}
    assert downloader.check_compatibility(metadata) == (True, [])
    monkeypatch.setenv("INDEX_SCHEMA_VERSION", "2")
    compatible, issues = downloader.check_compatibility(metadata)
    assert not compatible and any("newer" in issue for issue in issues)
    metadata["compatibility"]["schema_version"] = "999"
    monkeypatch.setenv("INDEX_SCHEMA_VERSION", "999")
    from mcp_server.core.errors import UnknownSchemaVersionError

    with pytest.raises(UnknownSchemaVersionError):
        downloader.check_compatibility(metadata)


def test_legacy_database_in_cwd_does_not_limit_artifact_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("INDEX_SCHEMA_VERSION", raising=False)
    with sqlite3.connect("code_index.db") as connection:
        connection.execute("CREATE TABLE schema_version (version INTEGER)")
        connection.execute("INSERT INTO schema_version VALUES (2)")
    metadata = {
        "compatibility": {
            "schema_version": str(SQLiteStore.SCHEMA_VERSION),
            "embedding_model": None,
        }
    }
    assert IndexArtifactDownloader(repo="synthetic/example").check_compatibility(metadata) == (
        True,
        [],
    )


def test_repository_retirement_joins_observer_before_closing_resources(tmp_path):
    from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

    calls = []
    observer = SimpleNamespace(
        stop=lambda: calls.append("stop"),
        join=lambda: calls.append("joined"),
    )
    owner = SimpleNamespace(
        _watch_lock=threading.RLock(),
        observers={"synthetic": observer},
        watchers={},
        _pending_syncs={},
        _retirements={},
        store_registry=SimpleNamespace(close=lambda repo_id, **kwargs: calls.append("store")),
        plugin_set_registry=SimpleNamespace(evict=lambda repo_id: calls.append("plugins")),
        semantic_indexer_registry=SimpleNamespace(
            evict=lambda repo_id, **kwargs: calls.append("vectors")
        ),
        dispatcher=SimpleNamespace(
            evict_repository_state=lambda *args, **kwargs: calls.append("dispatcher")
        ),
    )
    MultiRepositoryWatcher._stop_repo_watcher(
        owner, "synthetic", SimpleNamespace(path=str(tmp_path))
    )
    assert calls == ["stop", "joined", "store", "vectors", "dispatcher"]


@pytest.mark.parametrize("full_rescan", [False, True])
def test_retired_watcher_cannot_close_replacement_store_or_run_queued_sync(runtime, full_rescan):
    from concurrent.futures import ThreadPoolExecutor

    from mcp_server.indexing.lock_registry import lock_registry
    from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    old = registry.get(repo_id)
    stores = StoreRegistry.for_registry(registry)
    stores.get(repo_id)
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher._watch_lock = threading.RLock()
    watcher._pending_syncs = {}
    watcher._retirements = {}
    watcher.running = True
    watcher.registry = registry
    watcher.index_manager = MagicMock()
    watcher.changed_repos = set()
    watcher.watchers = {
        repo_id: SimpleNamespace(repo_path=repo, ctx=SimpleNamespace(registry_entry=old))
    }
    watcher.observers = {repo_id: MagicMock()}
    watcher.store_registry = stores
    watcher.plugin_set_registry = MagicMock()
    watcher.semantic_indexer_registry = MagicMock()
    watcher.dispatcher = MagicMock()
    watcher.executor = ThreadPoolExecutor(max_workers=1)
    try:
        with lock_registry.acquire(repo_id, repo_path=repo):
            if full_rescan:
                watcher.enqueue_full_rescan(repo_id)
            else:
                watcher.on_git_commit(repo_id, old.last_indexed_commit)
            pending, retired = watcher._pending_syncs[repo_id][0]
            registry.unregister_repository(repo_id)
            registry.register_repository(str(repo))
            replacement = stores.get(repo_id)
            stop = threading.Thread(target=watcher._stop_repo_watcher, args=(repo_id,))
            stop.start()
            assert retired.wait(2)
        stop.join(3)
        assert not stop.is_alive()
        watcher.index_manager.sync_repository_index.assert_not_called()
        watcher.plugin_set_registry.evict.assert_not_called()
        watcher.semantic_indexer_registry.evict.assert_called_once_with(repo_id, expected_owner=old)
        with replacement._get_connection() as connection:
            assert connection.execute("SELECT 1").fetchone()[0] == 1
        assert not registry.unregister_repository(repo_id, expected_owner=old)
    finally:
        watcher.executor.shutdown(wait=True, cancel_futures=True)
        stores.shutdown()


@pytest.mark.parametrize("policy", ["auto_sync", "active"])
def test_automatic_sync_rechecks_policy_at_mutation_admission(runtime, monkeypatch, policy):
    _repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    begin = registry.begin_generation_mutation

    def disable_before_begin(*args, **kwargs):
        with registry._transaction(write=True):
            registry._registry[repo_id][policy] = False
        return begin(*args, **kwargs)

    monkeypatch.setattr(registry, "begin_generation_mutation", disable_before_begin)
    result = manager.sync_repository_index(
        repo_id,
        force_full=True,
        expected_registration_id=before.registration_id,
        require_auto_sync=True,
    )
    assert result.action == "failed"
    after = registry.get(repo_id)
    assert after.index_generation == before.index_generation
    assert after.staleness_reason == before.staleness_reason
    assert after.last_sync_error == before.last_sync_error


def test_sync_rebuild_cannot_adopt_replacement_registration(runtime, monkeypatch):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    rebuild = manager._rebuild_repository_index_locked
    replacements = []

    def replace_before_rebuild(*args, **kwargs):
        registry.unregister_repository(repo_id)
        registry.register_repository(str(repo))
        replacements.append(registry.get(repo_id))
        return rebuild(*args, **kwargs)

    monkeypatch.setattr(manager, "_rebuild_repository_index_locked", replace_before_rebuild)
    result = manager.sync_repository_index(
        repo_id,
        force_full=True,
        expected_registration_id=before.registration_id,
        require_auto_sync=True,
    )
    assert result.action == "refused"
    assert registry.get(repo_id).index_generation == replacements[0].index_generation
    assert registry.get(repo_id).staleness_reason == replacements[0].staleness_reason


def test_scoped_mutation_cannot_adopt_replacement_registration(runtime, monkeypatch):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    manager.store_registry = StoreRegistry.for_registry(registry)
    resolver = RepoResolver(registry, manager.store_registry)
    resolver._index_manager = manager
    ctx = resolver.resolve_ready(repo)
    assert ctx is not None
    rebuild = manager._rebuild_repository_index_locked
    replacements = []

    def replace_before_rebuild(*args, **kwargs):
        registry.unregister_repository(repo_id)
        registry.register_repository(str(repo))
        replacements.append(registry.get(repo_id))
        return rebuild(*args, **kwargs)

    monkeypatch.setattr(manager, "_rebuild_repository_index_locked", replace_before_rebuild)
    with pytest.raises(RuntimeError, match="Staged mutation did not publish"):
        resolver.mutate(ctx, lambda _stage: None)
    assert registry.get(repo_id).index_generation == replacements[0].index_generation
    assert registry.get(repo_id).staleness_reason == replacements[0].staleness_reason


@pytest.mark.parametrize("change", ["registration", "auto_sync", "active"])
def test_retired_handler_and_sweep_do_not_adopt_replacement(runtime, change):
    from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    ctx = manager._resolve_ctx(repo_id)
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher.registry = registry
    watcher.repo_resolver = RepoResolver(registry, manager.store_registry)
    watcher.index_manager = MagicMock(store_registry=manager.store_registry)
    watcher.mark_repository_changed = MagicMock()
    handler = MultiRepositoryHandler.__new__(MultiRepositoryHandler)
    handler.repo_id, handler.repo_path, handler.ctx = repo_id, repo, ctx
    handler.parent_watcher = watcher
    sweeper = watcher._build_default_sweeper()
    assert sweeper._repo_roots_provider() == {repo_id: repo}
    if change == "registration":
        registry.unregister_repository(repo_id)
        registry.register_repository(str(repo))
    else:
        with registry._transaction(write=True):
            registry._registry[repo_id][change] = False
    assert not handler._reconcile_committed_event(repo / "hello.py")
    sweeper._on_repository_drift(repo_id)
    watcher.index_manager.sync_repository_index.assert_not_called()
    assert handler.ctx is ctx


def test_sync_all_binds_snapshot_owner_and_respects_active(runtime, monkeypatch):
    _repo, registry, repo_id, _store, manager = runtime
    info = registry.get(repo_id)
    monkeypatch.setattr(registry, "get_all_repositories", lambda: {repo_id: info})
    sync = MagicMock(return_value=IndexSyncResult(action="up_to_date", commit=""))
    monkeypatch.setattr(manager, "sync_repository_index", sync)
    manager.sync_all_repositories()
    sync.assert_called_once_with(
        repo_id,
        expected_registration_id=info.registration_id,
        require_auto_sync=True,
        force_full=False,
        reason=None,
    )
    sync.reset_mock()
    info.active = False
    assert manager.sync_all_repositories() == {}
    sync.assert_not_called()


def test_background_admission_timeout_is_logged_and_does_not_escape(tmp_path, monkeypatch, caplog):
    from mcp_server.watcher_multi_repo import MultiRepositoryWatcher

    owner = SimpleNamespace(path=str(tmp_path))
    monkeypatch.setattr(
        "mcp_server.watcher_multi_repo.lock_registry.acquire",
        MagicMock(side_effect=TimeoutError("synthetic private path")),
    )
    watcher = MultiRepositoryWatcher.__new__(MultiRepositoryWatcher)
    watcher.request_rescan = MagicMock()
    watcher._sync_admitted_repository("repo", "commit", owner, threading.Event())
    watcher.request_rescan.assert_called_once_with("repo")
    assert "Admitted sync failed for repo: TimeoutError" in caplog.text
    assert "synthetic private path" not in caplog.text


@pytest.mark.parametrize("boundary", ["download", "admission", "publication", "completion"])
@pytest.mark.parametrize("change", ["registration", "generation"])
def test_artifact_restore_cannot_adopt_replacement_owner(runtime, monkeypatch, boundary, change):
    from mcp_server.artifacts.freshness import FreshnessVerdict

    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    extracted = repo.parent / "downloaded"
    extracted.mkdir()
    SQLiteStore.snapshot_database(before.index_path, extracted / "current.db")
    downloader = IndexArtifactDownloader(repo="synthetic/example", index_manager=manager)
    replacements = []

    def replace_owner():
        if change == "registration":
            registry.unregister_repository(repo_id)
            registry.register_repository(str(repo))
        else:
            registry.update_indexed_commit(repo_id, before.last_indexed_commit, branch="main")
        replacements.append(registry.get(repo_id))

    def download(*args, **kwargs):
        if boundary == "download":
            replace_owner()
        return extracted

    monkeypatch.setattr(downloader, "download_artifact", download)
    monkeypatch.setattr(
        "mcp_server.artifacts.artifact_download.verify_artifact_freshness",
        lambda *args, **kwargs: FreshnessVerdict.FRESH,
    )
    if boundary == "admission":
        begin = registry.begin_generation_mutation

        def before_begin(*args, **kwargs):
            replace_owner()
            return begin(*args, **kwargs)

        monkeypatch.setattr(registry, "begin_generation_mutation", before_begin)
    elif boundary == "publication":
        monkeypatch.setattr(
            manager,
            "_rebuild_checkpoint",
            lambda stage: replace_owner() if stage == "before_provenance" else None,
        )
    elif boundary == "completion":
        restore = manager.restore_verified_artifact

        def after_restore(*args, **kwargs):
            result = restore(*args, **kwargs)
            assert result.action == "full_index"
            replace_owner()
            return result

        monkeypatch.setattr(manager, "restore_verified_artifact", after_restore)
    with pytest.raises(ValueError):
        downloader.download_selected_artifact(
            {"id": 1},
            output_dir=repo.parent / "output",
            repo_id=repo_id,
            repo_path=repo,
            target_commit=before.current_commit,
            expected_owner=before,
        )
    assert replacements
    after = registry.get(repo_id)
    assert after.registration_id == replacements[-1].registration_id
    assert after.index_generation == replacements[-1].index_generation
    assert after.staleness_reason == replacements[-1].staleness_reason
    assert after.last_sync_error == replacements[-1].last_sync_error


def test_dispatcher_shutdown_drains_every_owner():
    from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher

    dispatcher = EnhancedDispatcher.__new__(EnhancedDispatcher)
    semantic, plugins, manager, legacy = (MagicMock() for _ in range(4))
    dispatcher._semantic_registry = semantic
    dispatcher._plugin_set_registry = plugins
    dispatcher._multi_repo_manager = manager
    dispatcher._legacy_plugins = [legacy]
    dispatcher._lang_cache = {}
    semantic.shutdown.side_effect = RuntimeError("synthetic private marker")
    with pytest.raises(RuntimeError) as error:
        dispatcher.shutdown()
    assert "private marker" not in str(error.value)
    plugins.shutdown.assert_called_once()
    manager.close.assert_called_once()
    legacy.close.assert_called_once()
    assert dispatcher._legacy_plugins == [legacy]
    semantic.shutdown.side_effect = None
    dispatcher.shutdown()
    assert not dispatcher._legacy_plugins


def test_failed_stdio_shutdown_keeps_hard_exit_safeguard(tmp_path):
    program = r"""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
from mcp_server.cli import stdio_runner as runner
from mcp_server.artifacts import attestation

def fail_shutdown():
    threading.Thread(target=threading.Event().wait, daemon=False).start()
    raise RuntimeError("synthetic cleanup failure")

runner._SHUTDOWN_GRACE_SECONDS = 0.3
runner.initialize_stateless_services = lambda **kwargs: (
    MagicMock(), MagicMock(), SimpleNamespace(shutdown=fail_shutdown), MagicMock(), MagicMock()
)
runner.get_prometheus_exporter = MagicMock
attestation.warn_if_gh_attestation_missing = lambda: None
asyncio.run(runner._serve())
"""
    result = subprocess.run(
        [sys.executable, "-c", program],
        input="",
        capture_output=True,
        text=True,
        timeout=12,
        env={**os.environ, "SEMANTIC_SEARCH_ENABLED": "false", "MCP_TEST_MODE": "1"},
    )
    assert result.returncode == 1


@pytest.mark.parametrize("failure", ["copy", "integrity"])
def test_failed_legacy_install_leaves_no_partial_database(tmp_path, monkeypatch, failure):
    source = tmp_path / "source"
    source.mkdir()
    (source / "current.db").write_bytes(b"synthetic corrupt database")
    destination = tmp_path / "target"

    def fail_copy(reader, writer):
        writer.write(b"partial")
        raise OSError("synthetic disk full")

    if failure == "copy":
        monkeypatch.setattr("mcp_server.artifacts.artifact_download.shutil.copyfileobj", fail_copy)
    with pytest.raises((OSError, sqlite3.DatabaseError)):
        IndexArtifactDownloader(repo="synthetic/example").install_indexes(
            source, index_location=destination
        )
    assert not destination.exists()
    assert not list(tmp_path.glob(".mcp-restore-*"))


@pytest.mark.parametrize("payload", ["semantic-vectors.jsonl", "vector_index.qdrant", "rows"])
def test_legacy_install_refuses_unimported_vectors(tmp_path, payload):
    source = tmp_path / "source"
    source.mkdir()
    with sqlite3.connect(source / "current.db") as connection:
        connection.execute("CREATE TABLE semantic_points(point_id INTEGER)")
        if payload == "rows":
            connection.execute("INSERT INTO semantic_points VALUES(1)")
    if payload != "rows":
        (source / payload).write_text("{}\n")
    destination = tmp_path / "target"
    with pytest.raises(ValueError, match="registered"):
        IndexArtifactDownloader(repo="synthetic/example").install_indexes(
            source, index_location=destination
        )
    assert not destination.exists()


def test_discovery_uses_bounded_response_reader_with_independent_deadlines(monkeypatch):
    calls = []

    def bounded(command, output, limit, deadline):
        calls.append((command, limit, deadline))

    def unbounded(*args, **kwargs):
        raise AssertionError("Unbounded artifact discovery subprocess")

    monkeypatch.setattr("mcp_server.artifacts.artifact_download._download_bounded", bounded)
    monkeypatch.setattr("mcp_server.artifacts.artifact_download.subprocess.run", unbounded)
    assert IndexArtifactDownloader(repo="synthetic/example").list_artifacts() == []
    assert len(calls) == 2
    assert all(0 < limit <= 8 * 1024**2 for _, limit, _ in calls)
    assert calls[0][2] <= calls[1][2]


@pytest.mark.parametrize("change", ["registration", "generation", "commit"])
def test_stale_upload_completion_cannot_mutate_current_owner(runtime, change):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    if change == "registration":
        registry.unregister_repository(repo_id)
        registry.register_repository(str(repo))
    elif change == "generation":
        assert manager.rebuild_repository_index(repo_id).action == "full_index"
    else:
        registry.update_artifact_state(repo_id, last_indexed_commit="b" * 40)
    current = registry.get(repo_id)
    assert not registry.mark_artifact_published(
        repo_id,
        expected_registration_id=before.registration_id,
        expected_generation=before.index_generation,
        expected_commit=before.last_indexed_commit,
    )
    assert not registry.update_artifact_state(
        repo_id, expected_owner=before, artifact_health="publish_failed"
    )
    assert registry.get(repo_id) == current
    assert registry.mark_artifact_published(
        repo_id,
        expected_registration_id=current.registration_id,
        expected_generation=current.index_generation,
        expected_commit=current.last_indexed_commit,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["semantic_blocked", "semantic_failed"])
async def test_single_file_http_reindex_preserves_semantic_failure(runtime, monkeypatch, marker):
    from fastapi import HTTPException
    from starlette.requests import Request

    from mcp_server.dispatcher.dispatcher_enhanced import IndexResult, IndexResultStatus

    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    manager.store_registry = StoreRegistry.for_registry(registry)
    resolver = RepoResolver(registry, manager.store_registry)
    resolver._index_manager = manager
    ctx = resolver.resolve_ready(repo)
    monkeypatch.setattr(gateway, "repo_resolver", resolver)
    monkeypatch.setattr(gateway, "dispatcher", manager.dispatcher)
    monkeypatch.setattr(gateway, "get_repo_ctx", lambda request: ctx)
    target = next(repo.glob("*.py"))
    result = IndexResult(
        status=IndexResultStatus.INDEXED,
        path=target,
        observed_hash=None,
        actual_hash=None,
        semantic={marker: 1},
    )
    index_file = MagicMock(return_value=result)
    monkeypatch.setattr(manager.dispatcher, "index_file", index_file)
    request = Request(
        {"type": "http", "headers": [], "query_string": f"repository={repo_id}".encode()}
    )
    with pytest.raises(HTTPException):
        await gateway.reindex(request, path=str(target))
    index_file.assert_called_once()
    assert registry.get(repo_id).index_generation == before.index_generation
    assert registry.get(repo_id).staleness_reason == "partial_index_failure"


@pytest.mark.parametrize("boundary", ["probe", "list", "create", "upload", "verify"])
def test_upload_deadlines_are_shared_and_failures_are_not_retried(tmp_path, monkeypatch, boundary):
    monkeypatch.setenv("MCP_ATTESTATION_MODE", "skip")
    archive = tmp_path / "index.tar.gz"
    archive.write_bytes(b"synthetic archive")
    uploader = IndexArtifactUploader(repo="synthetic/example")
    calls = []

    def bounded(command, output, limit, deadline):
        step = (
            "list"
            if command[1] == "api" and "/releases?" in command[2]
            else (
                "verify"
                if command[1] == "api"
                else {
                    "--version": "probe",
                    "create": "create",
                    "upload": "upload",
                    "view": "verify",
                }.get(command[1] if command[1] == "--version" else command[2])
            )
        )
        calls.append((step, limit, deadline))
        assert limit == 1024**2
        assert time.monotonic() < deadline <= time.monotonic() + 301
        if step == boundary:
            raise subprocess.TimeoutExpired(command, 300)
        if step == "list":
            output.write(b"")

    def verify(tag, expected_assets, *, deadline, draft=False):
        calls.append(("verify", 1024**2, deadline))
        raise subprocess.TimeoutExpired(["gh", "release", "view", tag], 300)

    monkeypatch.setattr("mcp_server.artifacts.artifact_download._download_bounded", bounded)
    monkeypatch.setattr(uploader, "_verify_release_assets", verify)
    with pytest.raises(subprocess.TimeoutExpired):
        uploader.upload_direct(archive, {"checksum": uploader._calculate_checksum(archive)})
    assert [step for step, _, _ in calls] == ["probe", "list", "create", "upload", "verify"][
        : len(calls)
    ]
    assert len({deadline for step, _, deadline in calls if step != "probe"}) <= 1


def test_integer_schema_version_matches_known_string_contract(monkeypatch):
    from mcp_server.storage.sqlite_store import SQLiteStore

    monkeypatch.setenv("INDEX_SCHEMA_VERSION", str(SQLiteStore.SCHEMA_VERSION))
    compatible, issues = IndexArtifactDownloader(repo="synthetic/example").check_compatibility(
        {"compatibility": {"schema_version": SQLiteStore.SCHEMA_VERSION, "embedding_model": None}}
    )
    assert compatible, issues


def test_expired_deadline_refuses_before_starting_external_command(monkeypatch):
    from mcp_server.artifacts.artifact_download import _download_bounded

    start = MagicMock()
    monkeypatch.setattr(subprocess, "Popen", start)
    with pytest.raises(subprocess.TimeoutExpired):
        _download_bounded(["gh", "release", "create", "synthetic"], io.BytesIO(), 1024, 0)
    start.assert_not_called()


@pytest.mark.parametrize("outcome", ["semantic_failed", "semantic_blocked"])
def test_mixed_semantic_batch_cannot_publish_ready_generation(runtime, monkeypatch, outcome):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    before = registry.get(repo_id)
    original = manager.dispatcher.index_directory

    def mixed(*args, **kwargs):
        result = original(*args, **kwargs)
        result.update(semantic_stage="indexed", semantic_indexed=1, **{outcome: 1})
        return result

    monkeypatch.setattr(manager.dispatcher, "index_directory", mixed)
    assert manager.rebuild_repository_index(repo_id).action == "failed"
    assert registry.get(repo_id).index_generation == before.index_generation


def test_stale_store_replacement_observer_cannot_poison_new_registration(runtime, monkeypatch):
    repo, registry, repo_id, _store, manager = runtime
    assert manager.rebuild_repository_index(repo_id).action == "full_index"
    stores = StoreRegistry.for_registry(registry)
    stores.get(repo_id)
    info = registry.get(repo_id)
    replacement = info.index_path.with_suffix(".replacement")
    replacement.write_bytes(info.index_path.read_bytes())
    replacement.replace(info.index_path)
    update = registry.update_staleness_reason

    def race(*args, **kwargs):
        assert registry.unregister_repository(repo_id)
        assert registry.register_repository(str(repo)) == repo_id
        return update(*args, **kwargs)

    monkeypatch.setattr(registry, "update_staleness_reason", race)
    with pytest.raises(RuntimeError, match="replaced outside"):
        stores.get(repo_id)
    assert registry.get(repo_id).registration_id != info.registration_id
    assert registry.get(repo_id).staleness_reason != "partial_index_failure"


@pytest.mark.parametrize("backend", ["actions", "releases"])
def test_discovery_refuses_excessive_record_count(monkeypatch, backend):
    def response(command, target, limit, deadline):
        is_release = command[2].endswith("/releases")
        if is_release == (backend == "releases"):
            value = {"tag_name": "unrelated", "assets": []} if is_release else {"name": "unrelated"}
            target.write(((json.dumps(value) + "\n") * 10_001).encode())

    monkeypatch.setattr("mcp_server.artifacts.artifact_download._download_bounded", response)
    with pytest.raises(ValueError, match="item limit"):
        IndexArtifactDownloader(repo="synthetic/example").list_artifacts()


@pytest.mark.parametrize("trigger", ["advance", "force_push", "grammar_repair"])
@pytest.mark.parametrize("handoff", ["auto_sync", "active", "replacement"])
def test_queued_ref_poll_revalidates_automatic_owner(runtime, monkeypatch, trigger, handoff):
    from mcp_server.watcher.ref_poller import RefPoller

    repo, registry, repo_id, _store, manager = runtime
    snapshot = registry.get(repo_id)
    snapshot.last_indexed_commit = "before"
    poller = RefPoller(registry, manager, manager.dispatcher, MagicMock())
    monkeypatch.setattr(poller, "_current_branch", lambda path: snapshot.tracked_branch)
    monkeypatch.setattr(
        poller, "_read_ref", lambda *args: "before" if trigger == "grammar_repair" else "advanced"
    )
    monkeypatch.setattr(poller, "_coverage_recoverable", lambda info: True)
    monkeypatch.setattr(poller, "_is_ancestor", lambda *args: trigger != "force_push")
    original = manager.sync_repository_index
    outcomes = []

    def at_lock(repo_id, **kwargs):
        if handoff == "replacement":
            assert registry.unregister_repository(repo_id)
            assert registry.register_repository(str(repo)) == repo_id
        else:
            with registry._transaction(write=True):
                registry._registry[repo_id][handoff] = False
        monkeypatch.setattr(
            registry, "update_git_state", lambda *a: pytest.fail("observed new owner's checkout")
        )
        results = original(repo_id, **kwargs)
        outcomes.append((kwargs.get("force_full", False), results.action))

    monkeypatch.setattr(manager, "sync_repository_index", at_lock)
    monkeypatch.setattr(
        manager, "_start_force_full_exit_trace", lambda *a, **kw: pytest.fail("reset trace")
    )
    poller._poll_one(snapshot)
    assert outcomes == [(trigger == "force_push", "refused")]
    assert registry.get(repo_id).index_generation == snapshot.index_generation
