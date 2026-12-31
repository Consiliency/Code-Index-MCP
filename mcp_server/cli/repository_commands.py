"""CLI commands for repository management and git integration.

This module provides commands for managing the repository registry,
tracking repositories, and syncing indexes with git.
"""

import fcntl
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, cast

import click

# Add project root to path
project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from mcp_server.artifacts.commit_artifacts import CommitArtifactManager  # noqa: E402
from mcp_server.config.env_vars import (  # noqa: E402
    get_index_git_timeout_seconds,
    get_index_snapshot_stall_seconds,
)
from mcp_server.config.index_config import (  # noqa: E402
    INDEXING_DISABLED,
    index_config_problem,
    indexing_disabled,
)
from mcp_server.config.index_folder import (  # noqa: E402
    INDEX_FOLDER_NAME,
    UNTRACK_INDEX_COMMAND,
    keep_out_of_git,
    tracked_index_message,
)
from mcp_server.config.settings import (  # noqa: E402
    profile_endpoint_setting,
    reload_settings,
    summary_call_limit_hint,
)
from mcp_server.core.parse_failures import shown_names  # noqa: E402
from mcp_server.core.redaction import redact_secrets  # noqa: E402
from mcp_server.core.repo_resolver import RepoResolver  # noqa: E402
from mcp_server.dispatcher.dispatcher_enhanced import EnhancedDispatcher  # noqa: E402
from mcp_server.health.repo_status import build_health_row  # noqa: E402
from mcp_server.health.repository_readiness import (  # noqa: E402
    ReadinessClassifier,
    classify_coverage,
    coverage_note,
)
from mcp_server.indexing.summarization import ComprehensiveChunkWriter  # noqa: E402
from mcp_server.setup.semantic_preflight import run_semantic_preflight  # noqa: E402
from mcp_server.storage.git_index_manager import GitAwareIndexManager, IndexSyncResult  # noqa: E402
from mcp_server.storage.repository_registry import (  # noqa: E402
    MultipleWorktreesUnsupportedError,
    RepositoryRegistry,
)
from mcp_server.storage.sqlite_store import SQLiteStore  # noqa: E402
from mcp_server.storage.store_registry import StoreRegistry  # noqa: E402
from mcp_server.watcher.ref_poller import RefPoller  # noqa: E402
from mcp_server.watcher_multi_repo import MultiRepositoryWatcher  # noqa: E402

_DISABLED_LABEL = 'disabled by "enabled": false in .mcp-index.json'


@click.group()
def repository():
    """Repository management commands."""


def _print_rollout_surface(prefix: str, health_row: dict[str, Any]) -> None:
    rollout = health_row["rollout_status"]
    rollout_color = "green" if rollout == "ready" else "yellow"
    click.echo(click.style(f"{prefix}Rollout status: {rollout}", fg=rollout_color))
    if health_row.get("rollout_remediation"):
        click.echo(f"{prefix}Rollout remediation: {health_row['rollout_remediation']}")
    query_status = health_row["query_status"]
    query_color = "green" if query_status == "ready" else "yellow"
    click.echo(click.style(f"{prefix}Query surface: {query_status}", fg=query_color))
    if health_row.get("query_remediation"):
        click.echo(f"{prefix}Query remediation: {health_row['query_remediation']}")


def _print_coverage_gap(prefix: str, coverage: Optional[dict[str, Any]]) -> None:
    """Say what a usable index lacks, and name every file that ``coverage`` lists."""
    if not coverage or coverage.get("state") != "degraded":
        return
    click.echo(click.style(f"{prefix}{coverage_note(coverage)}", fg="yellow"))
    for entry in coverage.get("incomplete_files") or []:
        click.echo(f"{prefix}  - {shown_names([entry['file']])} ({entry['reason']})")
    click.echo(f"{prefix}Coverage remediation: {coverage.get('remediation')}")


def _print_semantic_evidence(prefix: str, evidence: dict[str, Any]) -> None:
    click.echo(f"{prefix}Summary-backed chunks: {evidence.get('summary_count', 0)}")
    click.echo(f"{prefix}Chunks missing summaries: {evidence.get('missing_summaries', 0)}")
    click.echo(f"{prefix}Vector-linked chunks: {evidence.get('vector_link_count', 0)}")
    click.echo(f"{prefix}Chunks missing vectors: {evidence.get('missing_vectors', 0)}")
    if evidence.get("collection") is not None:
        click.echo(f"{prefix}Active collection: {evidence.get('collection')}")
        click.echo(
            f"{prefix}Collection-matched links: {evidence.get('matching_collection_links', 0)}"
        )
        click.echo(f"{prefix}Collection mismatches: {evidence.get('collection_mismatches', 0)}")


def _print_sync_semantic_details(prefix: str, semantic: Optional[dict[str, Any]]) -> None:
    if not semantic:
        return
    if semantic.get("semantic_stage"):
        click.echo(f"{prefix}Semantic stage: {semantic['semantic_stage']}")
    if semantic.get("summary_passes") is not None:
        click.echo(f"{prefix}Summary passes: {semantic.get('summary_passes', 0)}")
    if semantic.get("summary_remaining_chunks") is not None:
        click.echo(
            f"{prefix}Summary remaining chunks: {semantic.get('summary_remaining_chunks', 0)}"
        )
    if semantic.get("summary_call_timed_out"):
        if semantic.get("summary_call_file_path"):
            click.echo(f"{prefix}Timed-out summary file: {semantic['summary_call_file_path']}")
        if semantic.get("summary_call_chunk_ids"):
            click.echo(
                f"{prefix}Timed-out summary chunks: {', '.join(semantic['summary_call_chunk_ids'])}"
            )
        if semantic.get("summary_call_timeout_seconds") is not None:
            click.echo(
                f"{prefix}Timed-out summary timeout: {semantic['summary_call_timeout_seconds']}"
            )


def _archive_tail_pair(repo_path: Path) -> tuple[Path, Path]:
    return (
        repo_path
        / "analysis_archive"
        / "scripts_archive"
        / "scripts_test_files"
        / "verify_mcp_fix.py",
        repo_path / "analysis_archive" / "semantic_vs_sql_comparison_1750926162.json",
    )


def _optimized_final_report_pair(repo_path: Path) -> tuple[Path, Path]:
    return (
        repo_path / "final_optimized_report_final_report_1750958096" / "final_report_data.json",
        repo_path
        / "final_optimized_report_final_report_1750958096"
        / "FINAL_OPTIMIZED_ANALYSIS_REPORT.md",
    )


def _print_force_full_exit_trace(
    prefix: str, trace: Optional[dict[str, Any]], repo_path: Optional[Path] = None
) -> None:
    if not trace:
        click.echo(f"\n{prefix}Force-full exit trace: missing")
        return
    click.echo("\nForce-full exit trace:")
    if trace.get("status"):
        click.echo(f"{prefix}Trace status: {trace['status']}")
    if trace.get("stage"):
        click.echo(f"{prefix}Trace stage: {trace['stage']}")
    if trace.get("stage_family"):
        click.echo(f"{prefix}Trace stage family: {trace['stage_family']}")
    if trace.get("trace_timestamp"):
        click.echo(f"{prefix}Trace timestamp: {trace['trace_timestamp']}")
    if _force_full_trace_is_stale(trace):
        click.echo(f"{prefix}Trace freshness: stale-running snapshot")
    if trace.get("blocker_source"):
        click.echo(f"{prefix}Trace blocker source: {trace['blocker_source']}")
    if trace.get("storage_failure_family"):
        click.echo(f"{prefix}Trace storage failure family: {trace['storage_failure_family']}")
    if trace.get("storage_failure_reason"):
        click.echo(f"{prefix}Trace storage failure reason: {trace['storage_failure_reason']}")
    if trace.get("storage_failure_message"):
        click.echo(f"{prefix}Trace storage failure message: {trace['storage_failure_message']}")
    if trace.get("current_commit"):
        click.echo(f"{prefix}Trace current commit: {trace['current_commit']}")
    if trace.get("indexed_commit_before") is not None:
        click.echo(f"{prefix}Trace indexed commit before: {trace['indexed_commit_before']}")
    if trace.get("last_progress_path"):
        click.echo(f"{prefix}Last progress path: {trace['last_progress_path']}")
    if trace.get("in_flight_path"):
        click.echo(f"{prefix}In-flight path: {trace['in_flight_path']}")
    if repo_path is not None:
        devcontainer_script, devcontainer_json = _devcontainer_tail_pair(repo_path)
        if trace.get("last_progress_path") == str(devcontainer_script.resolve()) and trace.get(
            "in_flight_path"
        ) == str(devcontainer_json.resolve()):
            click.echo(
                f"{prefix}Devcontainer tail pair: exact bounded shell-to-JSON handoff "
                f"preserved lexical progress into {devcontainer_json.relative_to(repo_path)}"
            )
        archive_script, archive_json = _archive_tail_pair(repo_path)
        if (
            trace.get("last_progress_path") == str(archive_json.resolve())
            and trace.get("in_flight_path") is None
        ):
            click.echo(
                f"{prefix}Archive-tail successor: exact bounded JSON indexing preserved lexical "
                f"progress beyond {archive_script}"
            )
        optimized_json, optimized_markdown = _optimized_final_report_pair(repo_path)
        if trace.get("last_progress_path") == str(optimized_json.resolve()) and trace.get(
            "in_flight_path"
        ) == str(optimized_markdown.resolve()):
            click.echo(
                f"{prefix}Optimized-report boundary: exact bounded JSON indexing preserved "
                f"lexical progress into {optimized_markdown.relative_to(repo_path)}"
            )
        if (
            trace.get("last_progress_path") == str(optimized_markdown.resolve())
            and trace.get("in_flight_path") is None
        ):
            click.echo(
                f"{prefix}Optimized-report successor: bounded Markdown indexing preserved lexical "
                f"progress beyond {optimized_json.relative_to(repo_path)}"
            )
    if trace.get("summary_call_file_path"):
        click.echo(f"{prefix}Timed-out summary file: {trace['summary_call_file_path']}")
    if trace.get("summary_call_chunk_ids"):
        click.echo(
            f"{prefix}Timed-out summary chunks: {', '.join(trace['summary_call_chunk_ids'])}"
        )
    if trace.get("summary_call_timeout_seconds") is not None:
        click.echo(f"{prefix}Timed-out summary timeout: {trace['summary_call_timeout_seconds']}")
    if trace.get("runtime_restore_performed"):
        mode = trace.get("runtime_restore_mode") or "unknown"
        click.echo(f"{prefix}Trace runtime restore: performed via {mode}")
    elif trace.get("runtime_restore_declined_reason"):
        click.echo(
            f"{prefix}Trace runtime restore: skipped - {trace['runtime_restore_declined_reason']}"
        )
    diagnostics = trace.get("storage_diagnostics")
    if isinstance(diagnostics, dict) and diagnostics:
        parts = []
        for key in ("status", "journal_mode", "readonly"):
            if key in diagnostics:
                parts.append(f"{key}={diagnostics[key]}")
        if parts:
            click.echo(f"{prefix}Trace storage diagnostics: {' '.join(parts)}")


def _force_full_trace_is_stale(trace: dict[str, Any]) -> bool:
    if trace.get("status") != "running":
        return False
    trace_timestamp = trace.get("trace_timestamp")
    if not isinstance(trace_timestamp, str) or not trace_timestamp:
        return False
    try:
        observed_at = datetime.fromisoformat(trace_timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    try:
        timeout_seconds = max(float(os.getenv("MCP_INDEX_LEXICAL_TIMEOUT_SECONDS", "20")), 1.0)
    except ValueError:
        timeout_seconds = 20.0
    age_seconds = (datetime.now(timezone.utc) - observed_at).total_seconds()
    if age_seconds < 0:
        return False
    # A healthy run refreshes the trace at least once per lexical file. The
    # snapshot phases are different (#112): the generation copy only fails
    # after its stall window, and while committed inputs are copied (or
    # listed, before the first blob) one git command may run for the git
    # timeout. Other stages keep the lexical threshold.
    threshold = timeout_seconds * 2
    stage = trace.get("stage")
    if stage in {"snapshot_generation", "snapshot_inputs", "force_full_started"}:
        threshold = max(threshold, get_index_snapshot_stall_seconds())
    if stage in {"snapshot_inputs", "force_full_started"}:
        threshold = max(threshold, get_index_git_timeout_seconds())
    return age_seconds > threshold


def _print_fast_report_boundary(prefix: str, repo_path: Path) -> None:
    for ignore_name in (".mcp-index-ignore", ".gitignore"):
        ignore_path = repo_path / ignore_name
        if not ignore_path.exists():
            continue
        try:
            for raw_line in ignore_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line == "fast_test_results/fast_report_*.md":
                    click.echo(
                        f"{prefix}Lexical boundary: ignoring generated fast-test reports matching "
                        "fast_test_results/fast_report_*.md"
                    )
                    return
        except OSError:
            return


def _print_test_workspace_boundary(prefix: str, repo_path: Path) -> None:
    for ignore_name in (".mcp-index-ignore", ".gitignore"):
        ignore_path = repo_path / ignore_name
        if not ignore_path.exists():
            continue
        try:
            for raw_line in ignore_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line == "test_workspace/":
                    click.echo(
                        f"{prefix}Lexical boundary: fixture repositories under test_workspace/ "
                        "are ignored during lexical walking"
                    )
                    return
        except OSError:
            return


def _print_ai_docs_overview_boundary(prefix: str, repo_path: Path) -> None:
    ai_docs_dir = repo_path / "ai_docs"
    if not ai_docs_dir.is_dir():
        return
    if any(path.is_file() for path in ai_docs_dir.glob("*_overview.md")):
        click.echo(
            f"{prefix}Lexical boundary: using bounded Markdown indexing for ai_docs/*_overview.md"
        )


def _print_jedi_markdown_boundary(prefix: str, repo_path: Path) -> None:
    jedi_doc = repo_path / "ai_docs" / "jedi.md"
    if jedi_doc.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for ai_docs/jedi.md"
        )


def _print_ai_docs_readme_tail_boundary(
    prefix: str, repo_path: Path, trace: Optional[dict[str, Any]]
) -> None:
    if not trace:
        return
    pair_paths = (
        repo_path / "ai_docs" / "prometheus_overview.md",
        repo_path / "ai_docs" / "README.md",
    )
    if not all(path.is_file() for path in pair_paths):
        return
    referenced = {trace.get("last_progress_path"), trace.get("in_flight_path")}
    resolved_pair_paths = {str(path.resolve()) for path in pair_paths}
    if referenced == resolved_pair_paths:
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "ai_docs/prometheus_overview.md -> ai_docs/README.md"
        )


def _print_architecture_api_markdown_boundary(prefix: str, repo_path: Path) -> None:
    seam_paths = (
        repo_path / "docs" / "architecture" / "P2B-known-limits.md",
        repo_path / "docs" / "api" / "API-REFERENCE.md",
    )
    if all(path.is_file() for path in seam_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "docs/architecture/P2B-known-limits.md -> docs/api/API-REFERENCE.md"
        )


def _print_validation_markdown_boundaries(prefix: str, repo_path: Path) -> None:
    for relative_path in (
        "docs/validation/ga-closeout-decision.md",
        "docs/validation/mre2e-evidence.md",
    ):
        if (repo_path / relative_path).is_file():
            click.echo(
                f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
                f"{relative_path}"
            )


def _print_claude_command_markdown_boundary(prefix: str, repo_path: Path) -> None:
    command_paths = (
        repo_path / ".claude" / "commands" / "execute-lane.md",
        repo_path / ".claude" / "commands" / "plan-phase.md",
    )
    if all(path.is_file() for path in command_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            ".claude/commands/execute-lane.md -> .claude/commands/plan-phase.md"
        )


def _print_benchmark_markdown_boundary(prefix: str, repo_path: Path) -> None:
    benchmark_paths = (
        repo_path
        / "docs"
        / "benchmarks"
        / "mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md",
        repo_path / "docs" / "benchmarks" / "production_benchmark.md",
    )
    if all(path.is_file() for path in benchmark_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "docs/benchmarks/mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md "
            "-> docs/benchmarks/production_benchmark.md"
        )


def _print_support_docs_markdown_boundary(prefix: str, repo_path: Path) -> None:
    support_doc_paths = (
        repo_path / "docs" / "markdown-table-of-contents.md",
        repo_path / "docs" / "SUPPORT_MATRIX.md",
    )
    if all(path.is_file() for path in support_doc_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "docs/markdown-table-of-contents.md -> docs/SUPPORT_MATRIX.md"
        )


def _print_late_v7_phase_plan_markdown_boundary(prefix: str, repo_path: Path) -> None:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md",
        repo_path / "plans" / "phase-plan-v7-SEMGARELTAIL.md",
    )
    if all(path.is_file() for path in phase_plan_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "plans/phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md -> "
            "plans/phase-plan-v7-SEMGARELTAIL.md"
        )


def _trace_references_path(trace: Optional[dict[str, Any]], path: Path) -> bool:
    if not trace:
        return False
    normalized = str(path.resolve())
    return normalized in {
        trace.get("last_progress_path"),
        trace.get("in_flight_path"),
    }


def _print_rebound_phase_plan_markdown_boundary(
    prefix: str, repo_path: Path, trace: Optional[dict[str, Any]]
) -> bool:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v7-SEMVERIFYSIMTAIL.md",
        repo_path / "plans" / "phase-plan-v7-SEMAPIDOCSTAIL.md",
    )
    if not all(path.is_file() for path in phase_plan_paths):
        return False
    if trace and any(
        _trace_references_path(
            trace,
            path,
        )
        for path in (
            repo_path / "plans" / "phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md",
            repo_path / "plans" / "phase-plan-v7-SEMGARELTAIL.md",
        )
    ):
        return False
    click.echo(
        f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
        "plans/phase-plan-v7-SEMVERIFYSIMTAIL.md -> "
        "plans/phase-plan-v7-SEMAPIDOCSTAIL.md"
    )
    return True


def _print_phase_plan_markdown_boundaries(
    prefix: str, repo_path: Path, trace: Optional[dict[str, Any]]
) -> None:
    if _print_rebound_phase_plan_markdown_boundary(prefix, repo_path, trace):
        return

    _print_late_v7_phase_plan_markdown_boundary(prefix, repo_path)


def _print_historical_phase_plan_markdown_boundary(prefix: str, repo_path: Path) -> None:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v6-WATCH.md",
        repo_path / "plans" / "phase-plan-v1-p19.md",
    )
    if all(path.is_file() for path in phase_plan_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "plans/phase-plan-v6-WATCH.md -> plans/phase-plan-v1-p19.md"
        )


def _print_historical_v1_phase_plan_markdown_boundary(prefix: str, repo_path: Path) -> None:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v1-p13.md",
        repo_path / "plans" / "phase-plan-v1-p3.md",
    )
    if all(path.is_file() for path in phase_plan_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "plans/phase-plan-v1-p13.md -> plans/phase-plan-v1-p3.md"
        )


def _print_mixed_version_phase_plan_markdown_boundary(prefix: str, repo_path: Path) -> None:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v7-SEMPHASETAIL.md",
        repo_path / "plans" / "phase-plan-v5-gagov.md",
    )
    if all(path.is_file() for path in phase_plan_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "plans/phase-plan-v7-SEMPHASETAIL.md -> plans/phase-plan-v5-gagov.md"
        )


def _print_semjedi_p4_phase_plan_markdown_boundary(prefix: str, repo_path: Path) -> None:
    phase_plan_paths = (
        repo_path / "plans" / "phase-plan-v7-SEMJEDI.md",
        repo_path / "plans" / "phase-plan-v1-p4.md",
    )
    if all(path.is_file() for path in phase_plan_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Markdown indexing for "
            "plans/phase-plan-v7-SEMJEDI.md -> plans/phase-plan-v1-p4.md"
        )


def _print_visual_report_python_boundary(prefix: str, repo_path: Path) -> None:
    script_path = repo_path / "scripts" / "create_multi_repo_visual_report.py"
    if script_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/create_multi_repo_visual_report.py"
        )


def _print_quick_validation_python_boundary(prefix: str, repo_path: Path) -> None:
    script_path = repo_path / "scripts" / "quick_mcp_vs_native_validation.py"
    if script_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/quick_mcp_vs_native_validation.py"
        )


def _print_validate_mcp_comprehensive_python_boundary(prefix: str, repo_path: Path) -> None:
    script_path = repo_path / "scripts" / "validate_mcp_comprehensive.py"
    if script_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/validate_mcp_comprehensive.py"
        )


def _print_run_reranking_tests_python_boundary(prefix: str, repo_path: Path) -> None:
    script_path = repo_path / "tests" / "root_tests" / "run_reranking_tests.py"
    if script_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/root_tests/run_reranking_tests.py"
        )


def _print_swift_database_efficiency_python_boundary(prefix: str, repo_path: Path) -> None:
    test_paths = (
        repo_path / "tests" / "root_tests" / "test_swift_plugin.py",
        repo_path / "tests" / "root_tests" / "test_mcp_database_efficiency.py",
    )
    if all(path.is_file() for path in test_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/root_tests/test_swift_plugin.py -> "
            "tests/root_tests/test_mcp_database_efficiency.py"
        )


def _print_route_auth_sandbox_python_boundary(prefix: str, repo_path: Path) -> None:
    test_paths = (
        repo_path / "tests" / "security" / "test_route_auth_coverage.py",
        repo_path / "tests" / "security" / "test_p24_sandbox_degradation.py",
    )
    if all(path.is_file() for path in test_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/security/test_route_auth_coverage.py -> "
            "tests/security/test_p24_sandbox_degradation.py"
        )


def _print_script_language_audit_python_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "migrate_large_index_to_multi_repo.py",
        repo_path / "scripts" / "check_index_languages.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/migrate_large_index_to_multi_repo.py -> "
            "scripts/check_index_languages.py"
        )


def _print_preflight_upgrade_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "preflight_upgrade.sh",
        repo_path / "scripts" / "test_mcp_protocol_direct.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded shell/Python indexing for "
            "scripts/preflight_upgrade.sh -> scripts/test_mcp_protocol_direct.py"
        )


def _print_verify_simulator_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "verify_embeddings.py",
        repo_path / "scripts" / "claude_code_behavior_simulator.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/verify_embeddings.py -> scripts/claude_code_behavior_simulator.py"
        )


def _print_embed_consolidation_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "create_semantic_embeddings.py",
        repo_path / "scripts" / "consolidate_real_performance_data.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/create_semantic_embeddings.py -> "
            "scripts/consolidate_real_performance_data.py"
        )


def _print_test_repo_index_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "check_test_index_schema.py",
        repo_path / "scripts" / "ensure_test_repos_indexed.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/check_test_index_schema.py -> "
            "scripts/ensure_test_repos_indexed.py"
        )


def _print_missing_repo_semantic_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "index_missing_repos_semantic.py",
        repo_path / "scripts" / "identify_working_indexes.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/index_missing_repos_semantic.py -> "
            "scripts/identify_working_indexes.py"
        )


def _print_utility_verification_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "utilities" / "prepare_index_for_upload.py",
        repo_path / "scripts" / "utilities" / "verify_tool_usage.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/utilities/prepare_index_for_upload.py -> "
            "scripts/utilities/verify_tool_usage.py"
        )


def _print_qdrant_report_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "map_repos_to_qdrant.py",
        repo_path / "scripts" / "create_claude_code_aware_report.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/map_repos_to_qdrant.py -> "
            "scripts/create_claude_code_aware_report.py"
        )


def _print_optimized_upload_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "execute_optimized_analysis.py",
        repo_path / "scripts" / "index-artifact-upload-v2.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/execute_optimized_analysis.py -> "
            "scripts/index-artifact-upload-v2.py"
        )


def _print_edit_retrieval_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "analyze_claude_code_edits.py",
        repo_path / "scripts" / "verify_mcp_retrieval.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/analyze_claude_code_edits.py -> "
            "scripts/verify_mcp_retrieval.py"
        )


def _print_comprehensive_query_full_sync_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "run_comprehensive_query_test.py",
        repo_path / "scripts" / "index_all_repos_semantic_full.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/run_comprehensive_query_test.py -> "
            "scripts/index_all_repos_semantic_full.py"
        )


def _print_centralization_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "real_strategic_recommendations.py",
        repo_path / "scripts" / "migrate_to_centralized.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/real_strategic_recommendations.py -> "
            "scripts/migrate_to_centralized.py"
        )


def _print_reindex_demo_script_boundary(prefix: str, repo_path: Path) -> None:
    script_paths = (
        repo_path / "scripts" / "reindex_current_repository.py",
        repo_path / "scripts" / "demo_centralized_indexes.py",
    )
    if all(path.is_file() for path in script_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "scripts/reindex_current_repository.py -> "
            "scripts/demo_centralized_indexes.py"
        )


def _print_artifact_publish_race_python_boundary(prefix: str, repo_path: Path) -> None:
    test_path = repo_path / "tests" / "test_artifact_publish_race.py"
    if test_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/test_artifact_publish_race.py"
        )


def _print_visualization_quick_charts_python_boundary(prefix: str, repo_path: Path) -> None:
    chart_path = repo_path / "mcp_server" / "visualization" / "quick_charts.py"
    if chart_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "mcp_server/visualization/quick_charts.py"
        )


def _print_docs_governance_contract_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "docs" / "test_mre2e_evidence_contract.py",
        repo_path / "tests" / "docs" / "test_gagov_governance_contract.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/docs/test_mre2e_evidence_contract.py -> "
            "tests/docs/test_gagov_governance_contract.py"
        )


def _print_docs_test_tail_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "docs" / "test_gaclose_evidence_closeout.py",
        repo_path / "tests" / "docs" / "test_p8_deployment_security.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/docs/test_gaclose_evidence_closeout.py -> "
            "tests/docs/test_p8_deployment_security.py"
        )


def _print_docs_contract_tail_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "docs" / "test_semincr_contract.py",
        repo_path / "tests" / "docs" / "test_gabase_ga_readiness_contract.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/docs/test_semincr_contract.py -> "
            "tests/docs/test_gabase_ga_readiness_contract.py"
        )


def _print_ga_release_docs_tail_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "docs" / "test_garc_rc_soak_contract.py",
        repo_path / "tests" / "docs" / "test_garel_ga_release_contract.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/docs/test_garc_rc_soak_contract.py -> "
            "tests/docs/test_garel_ga_release_contract.py"
        )


def _print_docs_truth_tail_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "docs" / "test_p23_doc_truth.py",
        repo_path / "tests" / "docs" / "test_semdogfood_evidence_contract.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/docs/test_p23_doc_truth.py -> "
            "tests/docs/test_semdogfood_evidence_contract.py"
        )


def _print_p24_plugin_tail_python_boundary(prefix: str, repo_path: Path) -> None:
    contract_paths = (
        repo_path / "tests" / "test_p24_plugin_availability.py",
        repo_path / "tests" / "test_dispatcher_extension_gating.py",
    )
    if all(path.is_file() for path in contract_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/test_p24_plugin_availability.py -> "
            "tests/test_dispatcher_extension_gating.py"
        )


def _print_mock_plugin_fixture_python_boundary(prefix: str, repo_path: Path) -> None:
    fixture_paths = (
        repo_path / "tests" / "security" / "fixtures" / "mock_plugin" / "plugin.py",
        repo_path / "tests" / "security" / "fixtures" / "mock_plugin" / "__init__.py",
    )
    if all(path.is_file() for path in fixture_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/security/fixtures/mock_plugin/plugin.py -> "
            "tests/security/fixtures/mock_plugin/__init__.py"
        )


def _print_integration_obs_smoke_python_boundary(prefix: str, repo_path: Path) -> None:
    test_paths = (
        repo_path / "tests" / "integration" / "__init__.py",
        repo_path / "tests" / "integration" / "obs" / "test_obs_smoke.py",
    )
    if all(path.is_file() for path in test_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded Python indexing for "
            "tests/integration/__init__.py -> "
            "tests/integration/obs/test_obs_smoke.py"
        )


def _print_devcontainer_json_boundary(prefix: str, repo_path: Path) -> None:
    config_path = repo_path / ".devcontainer" / "devcontainer.json"
    if config_path.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded JSON indexing for "
            ".devcontainer/devcontainer.json"
        )


def _devcontainer_tail_pair(repo_path: Path) -> tuple[Path, Path]:
    return (
        repo_path / ".devcontainer" / "post_create.sh",
        repo_path / ".devcontainer" / "devcontainer.json",
    )


def _print_archive_tail_json_boundary(prefix: str, repo_path: Path) -> None:
    archive_script, archive_json = _archive_tail_pair(repo_path)
    if archive_script.is_file() and archive_json.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded JSON indexing for "
            "analysis_archive/semantic_vs_sql_comparison_1750926162.json after "
            "analysis_archive/scripts_archive/scripts_test_files/verify_mcp_fix.py"
        )


def _print_optimized_final_report_boundary(prefix: str, repo_path: Path) -> None:
    optimized_json, optimized_markdown = _optimized_final_report_pair(repo_path)
    if optimized_json.is_file() and optimized_markdown.is_file():
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded JSON indexing for "
            "final_optimized_report_final_report_1750958096/final_report_data.json -> "
            "final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md"
        )


def _print_legacy_codex_phase_loop_boundary(prefix: str, repo_path: Path) -> None:
    legacy_paths = (
        repo_path
        / ".codex"
        / "phase-loop"
        / "runs"
        / "20260424T180441Z-01-gagov-execute"
        / "launch.json",
        repo_path
        / ".codex"
        / "phase-loop"
        / "runs"
        / "20260427T071807Z-02-artpub-execute"
        / "terminal-summary.json",
        repo_path / ".codex" / "phase-loop" / "archive" / "20260424T211515Z" / "events.jsonl",
        repo_path / ".codex" / "phase-loop" / "archive" / "20260424T211515Z" / "state.json",
    )
    if all(path.is_file() for path in legacy_paths):
        click.echo(
            f"{prefix}Lexical boundary: using exact bounded JSON/JSONL indexing for "
            "legacy .codex/phase-loop compatibility runtime artifacts while canonical "
            ".phase-loop remains authoritative"
        )


@repository.command()
@click.argument("path", type=click.Path(exists=True))
@click.option("--auto-sync/--no-auto-sync", default=True, help="Enable automatic synchronization")
@click.option("--artifacts/--no-artifacts", default=True, help="Enable artifact generation")
def register(path: str, auto_sync: bool, artifacts: bool):
    """Register a repository for tracking and indexing."""
    try:
        registry = RepositoryRegistry()
        repo_id = registry.register_repository(path, auto_sync=auto_sync)

        # Set artifact preference
        if not artifacts:
            registry.set_artifact_enabled(repo_id, False)

        repo_info = registry.get_repository(repo_id)
        if repo_info is None:
            raise ValueError(f"Failed to load registered repository: {repo_id}")
        repo_info = cast(Any, repo_info)

        click.echo(click.style(f"✓ Registered repository: {repo_info.name}", fg="green"))
        click.echo(f"  ID: {repo_id}")
        click.echo(f"  Path: {repo_info.path}")
        click.echo(f"  Remote: {repo_info.url or 'None'}")
        click.echo(f"  Auto-sync: {'Yes' if auto_sync else 'No'}")
        click.echo(f"  Artifacts: {'Yes' if artifacts else 'No'}")
        click.echo(f"  Artifact backend: {repo_info.artifact_backend or 'local_workspace'}")
        click.echo(f"  Artifact health: {repo_info.artifact_health or 'missing'}")

        # The Docker launcher and the index kit create the folder before any sync.
        keep_out_of_git(Path(repo_info.path) / INDEX_FOLDER_NAME)
        _warn_tracked_index(repo_info.path)

        # Check if index exists
        index_path = Path(repo_info.index_location) / "current.db"
        if not index_path.exists():
            click.echo(
                click.style(
                    "\nNote: No local runtime index found. Run 'mcp-index artifact pull --latest' or 'mcp-index repository sync' to prepare this repository.",
                    fg="yellow",
                )
            )

    except MultipleWorktreesUnsupportedError as e:
        details = e.to_dict()
        click.echo(click.style("✗ Failed to register repository", fg="red"), err=True)
        click.echo(f"  Code: {details['code']}", err=True)
        click.echo(f"  Registered path: {details['registered_path']}", err=True)
        click.echo(f"  Requested path: {details['requested_path']}", err=True)
        click.echo(f"  Git common dir: {details['git_common_dir']}", err=True)
        click.echo(f"  Remediation: {details['remediation']}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(click.style(f"✗ Failed to register repository: {e}", fg="red"), err=True)
        sys.exit(1)


@repository.command()
@click.option("--verbose", "-v", is_flag=True, help="Show detailed information")
def list(verbose: bool):
    """List all registered repositories."""
    try:
        registry = RepositoryRegistry()
        repos = registry.get_all_repositories()

        if not repos:
            click.echo("No repositories registered.")
            click.echo("Register a repository with: mcp-index repository register <path>")
            return

        click.echo(f"Registered repositories ({len(repos)}):\n")

        for repo_id, repo_info in repos.items():
            status_icon = "✓" if not repo_info.needs_update() else "⚠"
            sync_status = "auto" if repo_info.auto_sync else "manual"

            click.echo(f"{status_icon} {repo_info.name} [{repo_id[:8]}...]")
            click.echo(f"  Path: {repo_info.path}")
            if indexing_disabled(repo_info.path):
                click.echo(click.style(f"  Indexing: {_DISABLED_LABEL}", fg="yellow"))

            if verbose:
                click.echo(f"  Remote: {repo_info.url or 'None'}")
                click.echo(
                    f"  Current commit: {repo_info.current_commit[:8] if repo_info.current_commit else 'None'}"
                )
                click.echo(
                    f"  Indexed commit: {repo_info.last_indexed_commit[:8] if repo_info.last_indexed_commit else 'Never'}"
                )
                click.echo(f"  Last indexed: {repo_info.last_indexed or 'Never'}")
                click.echo(f"  Sync: {sync_status}")
                click.echo(
                    f"  Artifacts: {'enabled' if repo_info.artifact_enabled else 'disabled'}"
                )
                click.echo(f"  Artifact backend: {repo_info.artifact_backend or 'local_workspace'}")
                click.echo(f"  Artifact health: {repo_info.artifact_health or 'missing'}")
                click.echo(
                    "  Semantic profiles: "
                    + (
                        ", ".join(repo_info.available_semantic_profiles)
                        if repo_info.available_semantic_profiles
                        else "none"
                    )
                )
                click.echo(
                    f"  Last recovered commit: {repo_info.last_recovered_commit[:8] if repo_info.last_recovered_commit else 'Never'}"
                )
                click.echo(
                    f"  Last published commit: {repo_info.last_published_commit[:8] if repo_info.last_published_commit else 'Never'}"
                )

                health_row = build_health_row(repo_info, registry=registry)
                readiness = health_row["readiness"]
                color = "green" if health_row["ready"] else "yellow"
                click.echo(click.style(f"  Readiness: {readiness}", fg=color))
                if health_row["remediation"]:
                    click.echo(f"  Remediation: {health_row['remediation']}")
                _print_rollout_surface("  ", health_row)

            click.echo()

    except Exception as e:
        click.echo(click.style(f"✗ Error listing repositories: {e}", fg="red"), err=True)
        sys.exit(1)


@repository.command()
@click.argument("repo_id")
def unregister(repo_id: str):
    """Remove a repository from tracking."""
    try:
        registry = RepositoryRegistry()
        repo_info = registry.get_repository(repo_id)

        if not repo_info:
            # Try to find by name or path
            for rid, info in registry.get_all_repositories().items():
                if info.name == repo_id or info.path == repo_id:
                    repo_id = rid
                    repo_info = info
                    break

        if not repo_info:
            click.echo(click.style(f"✗ Repository not found: {repo_id}", fg="red"), err=True)
            sys.exit(1)

        # Confirm
        if not click.confirm(f"Remove {repo_info.name} from tracking?"):
            return

        store_registry = StoreRegistry.for_registry(registry)
        store_registry.close(repo_id)
        try:
            from mcp_server.plugins.plugin_set_registry import PluginSetRegistry

            PluginSetRegistry().evict(repo_id)
        except Exception:
            pass
        try:
            from mcp_server.utils.semantic_indexer_registry import SemanticIndexerRegistry

            SemanticIndexerRegistry(registry).evict(repo_id)
        except Exception:
            pass

        if registry.unregister_repository(repo_id):
            click.echo(click.style(f"✓ Unregistered repository: {repo_info.name}", fg="green"))
        else:
            click.echo(click.style("✗ Failed to unregister repository", fg="red"), err=True)
            sys.exit(1)

    except Exception as e:
        click.echo(click.style(f"✗ Error: {e}", fg="red"), err=True)
        sys.exit(1)


def strict_semantic_failure(result: IndexSyncResult) -> Optional[str]:
    """Say why a published update still fails the command in strict mode, if it does."""
    from mcp_server.config.settings import get_settings

    if not isinstance(getattr(result, "semantic_incomplete", None), dict):
        return None
    if not get_settings().semantic_strict_mode:
        return None
    return "Semantic work did not finish, and SEMANTIC_STRICT_MODE=true makes that an error"


def show_semantic_incomplete(result: IndexSyncResult, repo_id: str, *, name: str = "") -> None:
    """Warn when a sync published its text but could not finish semantic work."""
    problem = getattr(result, "semantic_incomplete", None)
    if not isinstance(problem, dict):
        return
    prefix = f"{name}: " if name else ""
    click.echo(
        click.style(
            f"⚠ {prefix}Text search is current, but semantic search is not ready: "
            f"{problem['error']} (stage: {problem['stage']}). Fix the cause, then run "
            f"'mcp-index repository sync --repo-id {repo_id}' to retry the missing part. "
            "If the cause is fixed and the problem remains, add --force-full to rebuild "
            "all vectors.",
            fg="yellow",
        ),
        err=True,
    )


def _warn_known_gap(result: IndexSyncResult, repo_info: Any) -> None:
    """Repeat what the index lacks when a sync had nothing to do; a build says it itself."""
    index_path = getattr(repo_info, "index_path", None)
    if result.action != "up_to_date" or not index_path:
        return
    coverage = classify_coverage(Path(index_path), Path(repo_info.path))
    if coverage and coverage["state"] == "degraded":
        click.echo(click.style(f"⚠ {coverage_note(coverage)}", fg="yellow"), err=True)


def _warn_tracked_index(repo_path: Any) -> None:
    """Say how to stop tracking the index, if Git does; change nothing."""
    message = tracked_index_message(repo_path)
    if message:
        click.echo(
            click.style(
                f"⚠ {message} To stop tracking it, run there: {UNTRACK_INDEX_COMMAND}\n"
                "  Then commit. The files stay on disk here; other clones lose them when they pull.",
                fg="yellow",
            ),
            err=True,
        )


def _show_sync_outcome(result: IndexSyncResult, repo_id: str, *, name: str = "") -> bool:
    """Display a completed sync and return whether it confirms a usable outcome."""
    prefix = f"{name}: " if name else ""
    if result.action == "up_to_date":
        message = "Already up to date" if name else "Repository is already up to date"
    elif result.action in {"indexed", "incremental_update", "full_index"}:
        message = f"Indexed {result.files_processed} files in {result.duration_seconds:.1f}s"
    elif result.action == "downloaded":
        message = "Downloaded index from artifact"
    else:
        _print_sync_semantic_details("  ", result.semantic)
        detail = result.error or (result.readiness or {}).get("remediation") or result.code
        message = f"✗ {prefix}Sync {result.action}"
        if detail:
            message += f": {detail}"
        if getattr(result, "previous_generation_serving", False) is True:
            message += ". The previous index was not changed."
        click.echo(click.style(message, fg="red"), err=True)
        return False

    click.echo(click.style(f"✓ {prefix}{message}", fg="green"))
    show_semantic_incomplete(result, repo_id, name=name)
    if result.action == "downloaded" and not name:
        click.echo(
            "  Next step: run 'mcp-index artifact reconcile-workspace' if you manage multiple local repositories."
        )
    strict_failure = strict_semantic_failure(result)
    if strict_failure:
        click.echo(click.style(f"✗ {prefix}{strict_failure}", fg="red"), err=True)
    return strict_failure is None


@repository.command()
@click.option("--repo-id", help="Repository ID (default: current directory)")
@click.option("--force-full", is_flag=True, help="Force full reindex instead of incremental")
@click.option("--all", "sync_all", is_flag=True, help="Sync every active auto-sync repository")
def sync(repo_id: Optional[str], force_full: bool, sync_all: bool):
    """Synchronize repository index with current git state."""
    if sync_all and repo_id:
        raise click.UsageError("--all and --repo-id cannot be combined")
    try:
        registry = RepositoryRegistry()
        store_registry = StoreRegistry.for_registry(registry)
        repo_resolver = RepoResolver(registry, store_registry)
        if not sync_all:
            if not repo_id:
                current = registry.get_repository_by_path(os.getcwd())
                if not current:
                    click.echo("✗ Current directory is not a registered repository", err=True)
                    click.echo("Register with: mcp-index repository register .")
                    sys.exit(1)
                repo_id = current.repository_id
            repo_info = registry.get_repository(repo_id)
            if not repo_info:
                click.echo(f"✗ Repository not found: {repo_id}", err=True)
                sys.exit(1)

        dispatcher = EnhancedDispatcher(
            semantic_search_enabled=reload_settings().semantic_search_enabled
        )
        index_manager = GitAwareIndexManager(
            registry, dispatcher, repo_resolver=repo_resolver, store_registry=store_registry
        )
        if sync_all:
            click.echo("Synchronizing all active auto-sync repositories...")
            failed = False
            disabled = 0
            attempted = 0
            for key, name, result in index_manager.iter_repository_sync(force_full=force_full):
                if result is None:
                    click.echo(f"Skipped {name} (inactive or auto-sync disabled)")
                    continue
                if result.code == INDEXING_DISABLED:
                    click.echo(f"Skipped {name}: {result.error}")
                    disabled += 1
                    continue
                attempted += 1
                if not _show_sync_outcome(result, key, name=name):
                    failed = True
                synced = registry.get_repository(key)
                if synced is not None:
                    _warn_known_gap(result, synced)
                    _warn_tracked_index(synced.path)
            if not attempted and not disabled:
                click.echo("No active auto-sync repositories.")
            if failed:
                sys.exit(1)
            return

        assert repo_id is not None and repo_info is not None
        click.echo(f"Synchronizing {repo_info.name}...")
        result = index_manager.sync_repository_index(
            repo_id,
            force_full=force_full,
            expected_registration_id=repo_info.registration_id,
            reason="operator requested --force-full" if force_full else None,
        )
        shown = _show_sync_outcome(result, repo_id)
        _warn_known_gap(result, repo_info)
        _warn_tracked_index(repo_info.path)
        if not shown:
            sys.exit(1)
    except Exception as e:
        click.echo(click.style(f"✗ Sync failed: {e}", fg="red"), err=True)
        sys.exit(1)


@repository.command()
@click.option("--repo-id", help="Repository ID")
def status(repo_id: Optional[str]):
    """Show detailed repository status."""
    try:
        registry = RepositoryRegistry()
        store_registry = StoreRegistry.for_registry(registry)
        repo_resolver = RepoResolver(registry, store_registry)

        if not repo_id:
            # Try current directory
            repo_info = registry.get_repository_by_path(os.getcwd())
            if repo_info:
                repo_id = repo_info.repository_id
            else:
                click.echo(
                    click.style("✗ Current directory is not a registered repository", fg="red"),
                    err=True,
                )
                sys.exit(1)

        assert repo_id is not None

        # Get repository status
        index_manager = GitAwareIndexManager(
            registry,
            repo_resolver=repo_resolver,
            store_registry=store_registry,
        )
        repo_id_str = repo_id
        status = index_manager.get_repository_status(repo_id_str)

        if "error" in status:
            click.echo(click.style(f"✗ {status['error']}", fg="red"), err=True)
            sys.exit(1)

        settings = reload_settings()
        semantic_preflight = run_semantic_preflight(
            settings=settings,
            profile=settings.get_semantic_default_profile(),
            strict=settings.semantic_strict_mode,
        ).to_dict()
        # Resolving a context would create a missing index, and create or migrate
        # the schema of an existing one. Status only looks.
        if status["index_exists"] and hasattr(repo_resolver, "resolve"):
            registered = cast(Any, registry.get_repository(repo_id))
            semantic_readiness = ReadinessClassifier.classify_semantic_registered(
                registered,
                SQLiteStore(str(registered.index_path), read_only=True),
            )
            status["semantic_readiness"] = semantic_readiness.state.value
            status["semantic_ready"] = semantic_readiness.ready
            status["semantic_readiness_code"] = semantic_readiness.code
            status["semantic_remediation"] = semantic_readiness.remediation
            status.setdefault("features", {}).setdefault("semantic", {})[
                "readiness"
            ] = semantic_readiness.to_dict()
        status["features"]["semantic"]["preflight"] = semantic_preflight

        # Display status
        click.echo(f"Repository: {status['name']}")
        click.echo(f"Path: {status['path']}")
        click.echo(f"ID: {status['repo_id']}")
        if indexing_disabled(status["path"]):
            click.echo(click.style(f"Indexing: {_DISABLED_LABEL}", fg="yellow"))
        elif problem := index_config_problem(status["path"]):
            click.echo(
                click.style(
                    f"Indexing: on; .mcp-index.json is ignored because of a problem: {problem}",
                    fg="yellow",
                )
            )
        click.echo()

        # Git status
        click.echo("Git Status:")
        click.echo(
            f"  Current commit: {status['current_commit'][:8] if status['current_commit'] else 'None'}"
        )
        click.echo(
            f"  Indexed commit: {status['last_indexed_commit'][:8] if status['last_indexed_commit'] else 'Never'}"
        )
        click.echo(
            click.style(
                f"  Readiness: {status['readiness']}",
                fg="green" if status["ready"] else "yellow",
            )
        )
        if status["remediation"]:
            click.echo(f"  Remediation: {status['remediation']}")
        _print_coverage_gap("  ", status.get("coverage"))
        click.echo(
            click.style(
                f"  Semantic readiness: {status['semantic_readiness']}",
                fg="green" if status.get("semantic_ready") else "yellow",
            )
        )
        if status.get("semantic_remediation"):
            click.echo(f"  Semantic remediation: {status['semantic_remediation']}")
        _print_rollout_surface("  ", status)

        # Index status
        click.echo("\nIndex Status:")
        if status["index_exists"]:
            click.echo(f"  Index size: {status['index_size_mb']:.1f} MB")
            click.echo(f"  Last indexed: {status['last_indexed'] or 'Unknown'}")
        else:
            click.echo(click.style("  No index found", fg="yellow"))
        if status.get("staleness_reason"):
            click.echo(f"  Staleness reason: {status['staleness_reason']}")
        if status.get("last_sync_error"):
            click.echo(f"  Last sync error: {status['last_sync_error']}")
        _print_fast_report_boundary("  ", Path(status["path"]))
        _print_test_workspace_boundary("  ", Path(status["path"]))
        _print_ai_docs_overview_boundary("  ", Path(status["path"]))
        _print_jedi_markdown_boundary("  ", Path(status["path"]))
        _print_ai_docs_readme_tail_boundary(
            "  ",
            Path(status["path"]),
            cast(Optional[dict[str, Any]], status.get("force_full_exit_trace")),
        )
        _print_architecture_api_markdown_boundary("  ", Path(status["path"]))
        _print_validation_markdown_boundaries("  ", Path(status["path"]))
        _print_claude_command_markdown_boundary("  ", Path(status["path"]))
        _print_benchmark_markdown_boundary("  ", Path(status["path"]))
        _print_support_docs_markdown_boundary("  ", Path(status["path"]))
        _print_phase_plan_markdown_boundaries(
            "  ", Path(status["path"]), status.get("force_full_exit_trace")
        )
        _print_historical_phase_plan_markdown_boundary("  ", Path(status["path"]))
        _print_historical_v1_phase_plan_markdown_boundary("  ", Path(status["path"]))
        _print_mixed_version_phase_plan_markdown_boundary("  ", Path(status["path"]))
        _print_semjedi_p4_phase_plan_markdown_boundary("  ", Path(status["path"]))
        _print_visual_report_python_boundary("  ", Path(status["path"]))
        _print_quick_validation_python_boundary("  ", Path(status["path"]))
        _print_validate_mcp_comprehensive_python_boundary("  ", Path(status["path"]))
        _print_run_reranking_tests_python_boundary("  ", Path(status["path"]))
        _print_swift_database_efficiency_python_boundary("  ", Path(status["path"]))
        _print_route_auth_sandbox_python_boundary("  ", Path(status["path"]))
        _print_script_language_audit_python_boundary("  ", Path(status["path"]))
        _print_preflight_upgrade_script_boundary("  ", Path(status["path"]))
        _print_verify_simulator_script_boundary("  ", Path(status["path"]))
        _print_embed_consolidation_script_boundary("  ", Path(status["path"]))
        _print_test_repo_index_script_boundary("  ", Path(status["path"]))
        _print_missing_repo_semantic_script_boundary("  ", Path(status["path"]))
        _print_utility_verification_script_boundary("  ", Path(status["path"]))
        _print_qdrant_report_script_boundary("  ", Path(status["path"]))
        _print_optimized_upload_script_boundary("  ", Path(status["path"]))
        _print_edit_retrieval_script_boundary("  ", Path(status["path"]))
        _print_comprehensive_query_full_sync_script_boundary("  ", Path(status["path"]))
        _print_centralization_script_boundary("  ", Path(status["path"]))
        _print_reindex_demo_script_boundary("  ", Path(status["path"]))
        _print_artifact_publish_race_python_boundary("  ", Path(status["path"]))
        _print_visualization_quick_charts_python_boundary("  ", Path(status["path"]))
        _print_docs_governance_contract_python_boundary("  ", Path(status["path"]))
        _print_docs_test_tail_python_boundary("  ", Path(status["path"]))
        _print_docs_contract_tail_python_boundary("  ", Path(status["path"]))
        _print_ga_release_docs_tail_python_boundary("  ", Path(status["path"]))
        _print_docs_truth_tail_python_boundary("  ", Path(status["path"]))
        _print_p24_plugin_tail_python_boundary("  ", Path(status["path"]))
        _print_mock_plugin_fixture_python_boundary("  ", Path(status["path"]))
        _print_integration_obs_smoke_python_boundary("  ", Path(status["path"]))
        _print_devcontainer_json_boundary("  ", Path(status["path"]))
        _print_archive_tail_json_boundary("  ", Path(status["path"]))
        _print_optimized_final_report_boundary("  ", Path(status["path"]))
        _print_legacy_codex_phase_loop_boundary("  ", Path(status["path"]))
        _print_force_full_exit_trace(
            "  ", status.get("force_full_exit_trace"), Path(status["path"])
        )

        semantic_preflight = status["features"]["semantic"].get("preflight") or {}
        blocker = semantic_preflight.get("blocker") or {}
        effective_config = semantic_preflight.get("effective_config") or {}
        click.echo("\nSemantic Preflight:")
        click.echo(
            "  Active-profile preflight: "
            + ("ready" if semantic_preflight.get("overall_ready") else "blocked")
        )
        click.echo(
            "  Can write semantic vectors: "
            + ("yes" if semantic_preflight.get("can_write_semantic_vectors") else "no")
        )
        if blocker:
            click.echo(f"  Blocker: {blocker.get('code')} - {blocker.get('message')}")
            for fix in blocker.get("remediation") or []:
                click.echo(f"  Remediation: {fix}")
        if effective_config:
            click.echo(f"  Active profile: {effective_config.get('selected_profile')}")
            click.echo(f"  Active collection: {effective_config.get('collection_name')}")
            bootstrap_state = (
                "reused" if semantic_preflight.get("can_write_semantic_vectors") else "blocked"
            )
            click.echo(f"  Collection bootstrap state: {bootstrap_state}")
        semantic_evidence = (
            status.get("features", {}).get("semantic", {}).get("readiness", {}).get("evidence")
            or {}
        )
        if semantic_evidence:
            click.echo("\nSemantic Evidence:")
            _print_semantic_evidence("  ", semantic_evidence)

        # Settings
        click.echo("\nSettings:")
        click.echo(f"  Auto-sync: {'Yes' if status['auto_sync'] else 'No'}")
        click.echo(f"  Artifacts: {'Yes' if status['artifact_enabled'] else 'No'}")
        click.echo(f"  Artifact backend: {status['artifact_backend'] or 'local_workspace'}")
        click.echo(f"  Artifact health: {status['artifact_health'] or 'missing'}")

    except Exception as e:
        click.echo(click.style(f"✗ Error: {e}", fg="red"), err=True)
        sys.exit(1)


class _PrefillRefused(Exception):
    """A clean refusal: nothing was written to the index."""

    def __init__(self, reason: str, message: str, remediation: Optional[str] = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.remediation = remediation


# Passes are small so progress is reported, and the stop checks run, often.
_PREFILL_PASS_CHUNKS = 64
_PREFILL_LOCK_TIMEOUT_SECONDS = 2.0
# A registry marker a staged rebuild leaves while it owns (or crashed owning)
# the generation transition. The prefill never writes while one is present.
_STAGED_REBUILD_MARKERS = {"index_building", "index_publication_pending"}


def _find_registered_repository(registry: RepositoryRegistry, selector: str) -> Optional[Any]:
    """Resolve a repository ID, name or registered path (or a path inside one)."""
    repo_info = registry.get_repository(selector)
    if repo_info:
        return repo_info
    for info in registry.get_all_repositories().values():
        if info.name == selector or info.path == selector:
            return info
    if Path(selector).exists():
        return registry.get_repository_by_path(str(Path(selector).resolve()))
    return None


def _staging_dirs(repo_info: Any) -> tuple[Path, ...]:
    # (``list`` is shadowed by the ``repository list`` command in this module.)
    index_location = getattr(repo_info, "index_location", None)
    if not index_location:
        return ()
    return tuple(sorted(Path(index_location).glob(".current.db.staging-*")))


def _check_prefill_readiness(repo_info: Any) -> Any:
    """Refuse unless the published index is the ready, current generation."""
    if getattr(repo_info, "staleness_reason", None) in _STAGED_REBUILD_MARKERS:
        raise _PrefillRefused(
            "staged_rebuild_in_progress",
            "A staged rebuild owns this repository's generation transition "
            f"(staleness_reason={repo_info.staleness_reason}); summaries are only "
            "prefilled into a published, ready index.",
            "Wait for the rebuild to finish. If it was interrupted, run `mcp-index repository "
            "sync` with SEMANTIC_SEARCH_ENABLED=false to replace it. Then retry.",
        )
    readiness = ReadinessClassifier.classify_registered(repo_info)
    if readiness.state.value == "index_building":
        raise _PrefillRefused(
            "staged_rebuild_in_progress",
            "The repository index is being built.",
            readiness.remediation,
        )
    if not readiness.ready:
        raise _PrefillRefused(
            "repository_not_ready",
            f"Repository readiness is {readiness.state.value}, not ready.",
            readiness.remediation,
        )
    return readiness


class _PublishedCommitChunkWriter(ComprehensiveChunkWriter):
    """Summarize a published index from its own commit, never the checkout.

    Chunk text already comes from the published index; this makes the file
    context come from the published commit as well, read with ``git cat-file
    blob`` the way the staged build snapshots its inputs. Edits, commits or
    checkouts during a window therefore cannot leak into a stored summary.
    """

    # The first interrupt or elapsed window drains only the generation in flight.
    finish_in_flight = True

    def __init__(self, *args: Any, repo_path: Path, commit: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._repo_path = Path(repo_path).resolve()
        self._commit = commit

    def _read_scope_file_content(self, file_path: str) -> str:
        import subprocess

        try:
            relative = Path(file_path).resolve(strict=False).relative_to(self._repo_path)
        except ValueError:
            return ""  # Retained rows outside the checkout have no committed blob.
        try:
            blob = subprocess.run(
                ["git", "cat-file", "blob", f"{self._commit}:{relative.as_posix()}"],
                cwd=self._repo_path,
                capture_output=True,
                timeout=get_index_git_timeout_seconds(),
                check=False,
            )
        except OSError, subprocess.TimeoutExpired:
            return ""
        if blob.returncode != 0:
            return ""
        return blob.stdout.decode("utf-8", errors="replace")


def _build_prefill_writer(
    index_path: Path, *, repo_path: Path, commit: str
) -> tuple[Any, dict[str, Any]]:
    """Build the summary writer with the staged semantic build's contract.

    ``EnhancedDispatcher.rebuild_semantic_for_paths`` and
    ``get_semantic_summary_contract`` construct ``ComprehensiveChunkWriter``
    from ``reload_settings()``, the resolved default profile and that profile's
    summarization config. ``_prompt_fingerprint`` depends only on those inputs,
    so rows written here carry the profile ID and prompt fingerprint that
    ``SQLiteStore.prepare_generation`` keeps for the next staged rebuild.
    """
    settings = reload_settings()
    profile_id = settings.get_semantic_default_profile()
    if not profile_id:
        raise _PrefillRefused(
            "summarization_unconfigured",
            "No semantic profile is configured, so there is no summary contract to fill.",
            "Set SEMANTIC_DEFAULT_PROFILE (and its summarization endpoint), then retry.",
        )
    summarization_config = settings.get_profile_summarization_config(profile_id)
    summarization_config["profile_id"] = profile_id
    writer = _PublishedCommitChunkWriter(
        db_path=str(index_path),
        qdrant_client=None,
        summarization_config=summarization_config,
        repo_path=repo_path,
        commit=commit,
    )
    if switched_off := writer.switched_off():
        raise _PrefillRefused(
            "summarization_disabled",
            switched_off,
            "Switch it on again in the profile, then retry.",
        )
    if not writer.can_summarize():
        raise _PrefillRefused(
            "summarization_unconfigured",
            f"Semantic summarization is not configured for profile '{profile_id}' "
            "(no summarization endpoint or permitted provider key).",
            writer.refusal()
            or "Configure the profile's summarization endpoint (for oss_high, "
            f"{profile_endpoint_setting('SEMANTIC_ENRICHMENT_BASE_URL', 'enrichment_api_base')}) "
            "or a permitted provider key, then retry.",
        )
    contract = {
        "profile_id": profile_id,
        "call_limit_hint": summary_call_limit_hint(settings, profile_id),
        "prompt_fingerprint": writer._prompt_fingerprint(),
        "semantic_search_enabled": bool(settings.semantic_search_enabled),
    }
    return writer, contract


def _published_index_change(
    registry: RepositoryRegistry, repo_id: str, published: tuple[Any, Any, Path, Any]
) -> Optional[str]:
    """Describe a change to the published index since the window started.

    The writer lock keeps other index writers out, but not registry edits such
    as ``repository unregister``, so the command checks this after every pass
    and before reporting success. Checkout edits, commits and branch switches are not
    changes here: summaries are built only from the published index and its
    commit, and the next staged rebuild already drops the ones for files whose
    committed content changed.
    """
    current = registry.get_repository(repo_id)
    if current is None:
        return "the repository was unregistered"
    if getattr(current, "staleness_reason", None) in _STAGED_REBUILD_MARKERS:
        return f"a staged rebuild marker appeared ({current.staleness_reason})"
    registration_id, generation, index_path, commit = published
    if getattr(current, "registration_id", None) != registration_id:
        return "the repository registration changed"
    if current.index_generation != generation or not current.index_path:
        return "the published generation changed"
    if Path(current.index_path).resolve() != index_path:
        return "the published index path changed"
    if current.last_indexed_commit != commit:
        return "the published commit changed"
    return None


def _close_writer_store(writer: Any) -> None:
    store = getattr(writer, "_sqlite_store", None)
    if store is not None:
        store.close()


class _PrefillStop:
    """Stop between summary calls on SIGINT/SIGTERM; a second SIGINT aborts now."""

    def __init__(self) -> None:
        self.requested_by: Optional[str] = None
        self._previous: dict[int, Any] = {}

    def __enter__(self) -> "_PrefillStop":
        import signal

        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                self._previous[signum] = signal.signal(signum, self._handle)
            except ValueError:
                # Not the main thread: signals cannot be observed here.
                break
        return self

    def __exit__(self, *_exc: Any) -> None:
        import signal

        for signum, handler in self._previous.items():
            signal.signal(signum, handler)
        self._previous.clear()

    def _handle(self, signum: int, _frame: Any) -> None:
        import signal

        if self.requested_by is not None and signum == signal.SIGINT:
            raise KeyboardInterrupt
        self.requested_by = signal.Signals(signum).name
        click.echo(
            "Stop requested: finishing the current summary call; "
            "press Ctrl-C again to abort it.",
            err=True,
        )

    @property
    def requested(self) -> bool:
        return self.requested_by is not None


async def _run_summary_prefill(
    writer: Any,
    *,
    limit: int,
    max_seconds: float,
    stop: _PrefillStop,
    started: float,
    report: Any,
    missing: int,
    published_change: Any,
) -> dict[str, Any]:
    """Summarize in passes, counting progress from durable missing counts.

    The writer reports its own committed rows. Keep measuring the published
    backlog directly for progress, the ``--limit`` budget and stall detection.
    """
    import time

    written = 0
    attempted = 0
    passes = 0
    stop_reason = "drained"
    blocked_reason: Optional[str] = None
    detail: Optional[str] = None

    def window_closed() -> bool:
        return bool(max_seconds) and time.monotonic() - started >= max_seconds

    def should_stop() -> bool:
        return stop.requested or window_closed()

    while True:
        if stop.requested:
            stop_reason = "interrupted"
            break
        if limit and written >= limit:
            stop_reason = "limit"
            break
        if window_closed():
            stop_reason = "max_seconds"
            break
        pass_chunks = _PREFILL_PASS_CHUNKS
        if limit:
            pass_chunks = min(pass_chunks, limit - written)
        result = await writer.process_scope(
            limit=pass_chunks, max_batches=1, cancel_check=should_stop
        )
        passes += 1
        remaining = writer._count_unsummarized_rows()
        stored = max(0, missing - remaining)
        missing = remaining
        written += stored
        attempted += result.chunks_attempted
        report(written, remaining)
        # Recheck before reading any outcome: a success (drained, or the limit
        # or window on the next iteration) must not be reported for a
        # repository that changed or was unregistered during this pass.
        detail = published_change()
        if detail is not None:
            stop_reason = "published_index_changed"
            break
        if result.cancelled:
            stop_reason = "interrupted" if stop.requested else "max_seconds"
            break
        if remaining == 0:
            stop_reason = "drained"
            break
        if should_stop():
            # A stop that cut a per-chunk fallback short inside the pass is
            # a stop, not a stall.
            stop_reason = "interrupted" if stop.requested else "max_seconds"
            break
        if stored == 0:
            # A whole pass stored nothing (no output, or only unknown chunk
            # IDs); retrying the same chunks immediately would spin.
            stop_reason = "no_progress"
            blocked_reason = result.blocked_call_reason
            break
    if passes == 0:
        # No pass ran (for example the window closed before the first one), so
        # the post-pass recheck never happened; check before reporting success.
        detail = published_change()
        if detail is not None:
            stop_reason = "published_index_changed"
    return {
        "written": written,
        "attempted": attempted,
        "passes": passes,
        "stop_reason": stop_reason,
        "blocked_call_reason": blocked_reason,
        "detail": detail,
    }


_PREFILL_STATUS = {
    "drained": "complete",
    "limit": "partial",
    "max_seconds": "partial",
    "interrupted": "interrupted",
    "no_progress": "stalled",
    "published_index_changed": "aborted",
}
_PREFILL_EXIT_CODE = {
    "complete": 0,
    "partial": 0,
    "interrupted": 130,
    "stalled": 1,
    "aborted": 1,
}


@repository.command()
@click.argument("repo")
@click.option(
    "--limit",
    type=click.IntRange(min=0),
    default=0,
    show_default=True,
    help="Stop after writing this many chunk summaries (0 = unbounded)",
)
@click.option(
    "--max-seconds",
    type=click.FloatRange(min=0),
    default=0,
    show_default=True,
    help="Stop starting new summary calls after this many seconds (0 = unbounded)",
)
@click.option("--json", "as_json", is_flag=True, help="Print a final JSON summary on stdout")
def summarize(repo: str, limit: int, max_seconds: float, as_json: bool):
    """Prefill authoritative chunk summaries into the published index.

    Writes the summaries a semantic `sync --force-full` needs into the ready,
    published index of REPO (an ID, name or path) under its writer lock, so the
    work survives between runs. A rerun continues with the chunks still
    missing a summary; the next staged rebuild reuses every one of them.
    """
    import asyncio
    import contextlib
    import json as json_module
    import time

    from mcp_server.indexing.lock_registry import lock_registry

    started = time.monotonic()

    def emit_refusal(refusal: _PrefillRefused) -> None:
        if as_json:
            click.echo(
                json_module.dumps(
                    {
                        "status": "refused",
                        "reason": refusal.reason,
                        "message": refusal.message,
                        "remediation": refusal.remediation,
                    },
                    indent=2,
                )
            )
        click.echo(click.style(f"✗ {refusal.message}", fg="red"), err=True)
        if refusal.remediation:
            click.echo(f"  Remediation: {refusal.remediation}", err=True)
        sys.exit(1)

    def report(written: int, remaining: int) -> None:
        click.echo(
            f"  written {written}, remaining {remaining}, "
            f"elapsed {time.monotonic() - started:.1f}s",
            err=as_json,
        )

    try:
        registry = RepositoryRegistry()
        repo_info = _find_registered_repository(registry, repo)
        if repo_info is None:
            raise _PrefillRefused(
                "repository_not_registered",
                f"Repository not registered: {repo}",
                "Register it with `mcp-index repository register <path>` and sync it first.",
            )
        repo_id = repo_info.repository_id
        _check_prefill_readiness(repo_info)
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(
                    lock_registry.acquire(
                        repo_id,
                        repo_path=Path(repo_info.path),
                        timeout=_PREFILL_LOCK_TIMEOUT_SECONDS,
                    )
                )
            except TimeoutError:
                if _staging_dirs(repo_info):
                    raise _PrefillRefused(
                        "staged_rebuild_in_progress",
                        "A staged rebuild holds the repository writer lock.",
                        "Wait for the rebuild to finish, then retry.",
                    )
                raise _PrefillRefused(
                    "writer_lock_held",
                    "Another index writer holds the repository writer lock.",
                    "Wait for the running sync or watcher update to finish, then retry.",
                )
            # Recheck under the lock: a rebuild may have published or failed
            # between the first check and admission.
            repo_info = registry.get_repository(repo_id)
            if repo_info is None:
                raise _PrefillRefused(
                    "repository_not_registered", f"Repository not registered: {repo}"
                )
            _check_prefill_readiness(repo_info)
            index_path = Path(repo_info.index_path).resolve()
            published = (
                getattr(repo_info, "registration_id", None),
                repo_info.index_generation,
                index_path,
                repo_info.last_indexed_commit,
            )
            writer, contract = _build_prefill_writer(
                index_path,
                repo_path=Path(repo_info.path),
                commit=str(repo_info.last_indexed_commit),
            )
            held.callback(_close_writer_store, writer)
            remaining_at_start = writer._count_unsummarized_rows()
            click.echo(
                f"Prefilling summaries for {repo_info.name} "
                f"(profile {contract['profile_id']}, generation "
                f"{repo_info.index_generation or 'legacy'}): "
                f"{remaining_at_start} chunks missing a summary",
                err=as_json,
            )
            if not contract["semantic_search_enabled"]:
                click.echo(
                    "  Note: SEMANTIC_SEARCH_ENABLED is off; these summaries are kept "
                    "and used once a semantic-enabled rebuild runs.",
                    err=as_json,
                )
            outcome: dict[str, Any]
            # The --max-seconds window covers summarizing, not admission.
            started = time.monotonic()
            with _PrefillStop() as stop:
                try:
                    outcome = asyncio.run(
                        _run_summary_prefill(
                            writer,
                            limit=limit,
                            max_seconds=max_seconds,
                            stop=stop,
                            started=started,
                            report=report,
                            missing=remaining_at_start,
                            published_change=lambda: _published_index_change(
                                registry, repo_id, published
                            ),
                        )
                    )
                except KeyboardInterrupt:
                    # Aborted mid-call: the counts come from what is durable.
                    outcome = {
                        "written": None,
                        "attempted": None,
                        "passes": None,
                        "stop_reason": "interrupted",
                        "blocked_call_reason": None,
                        "detail": None,
                    }
            remaining = writer._count_unsummarized_rows()
            if outcome["written"] is None:
                outcome["written"] = max(0, remaining_at_start - remaining)
    except _PrefillRefused as refusal:
        emit_refusal(refusal)
        return
    except Exception as exc:
        reason = redact_secrets(str(exc))
        click.echo(click.style(f"✗ Summary prefill failed: {reason}", fg="red"), err=True)
        sys.exit(1)

    status_value = _PREFILL_STATUS[outcome["stop_reason"]]
    summary = {
        "status": status_value,
        "stop_reason": outcome["stop_reason"],
        "repository_id": repo_id,
        "repository": repo_info.name,
        "index_generation": repo_info.index_generation,
        "index_path": str(index_path),
        "profile_id": contract["profile_id"],
        "prompt_fingerprint": contract["prompt_fingerprint"],
        "semantic_search_enabled": contract["semantic_search_enabled"],
        "written": outcome["written"],
        "attempted": outcome["attempted"],
        "passes": outcome["passes"],
        "remaining_at_start": remaining_at_start,
        "remaining": remaining,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "limit": limit,
        "max_seconds": max_seconds,
    }
    if outcome.get("blocked_call_reason"):
        summary["blocked_call_reason"] = outcome["blocked_call_reason"]
        if outcome["blocked_call_reason"] == "timeout":
            summary["remediation"] = (
                "A summary call reached its time limit. Check the summarization endpoint. "
                f"If it works but is slow, {contract['call_limit_hint']}. Then rerun."
            )
    if outcome.get("detail"):
        summary["detail"] = outcome["detail"]
    if as_json:
        click.echo(json_module.dumps(summary, indent=2))
    else:
        colour = {"complete": "green", "partial": "yellow"}.get(status_value, "red")
        click.echo(
            click.style(
                f"{'✓' if status_value in {'complete', 'partial'} else '✗'} "
                f"Summary prefill {status_value} ({outcome['stop_reason']}): "
                f"wrote {summary['written']}, {remaining} remaining, "
                f"{summary['elapsed_seconds']:.1f}s",
                fg=colour,
            )
        )
        if remaining == 0:
            click.echo(
                "  Next: `mcp-index repository sync --force-full` reuses these summaries "
                "and only embeds."
            )
        elif status_value == "stalled":
            click.echo(
                "  No summary was stored in the last pass. "
                + summary.get(
                    "remediation",
                    "Check the summarization endpoint, then rerun to continue.",
                )
            )
        elif status_value == "aborted":
            click.echo(
                f"  Stopped because {outcome['detail']}; what was stored is kept. "
                "Check `mcp-index repository status`, then rerun."
            )
        else:
            click.echo("  Rerun the same command to continue with the remaining chunks.")
    sys.exit(_PREFILL_EXIT_CODE[status_value])


@repository.command()
@click.argument("search_paths", nargs=-1, required=True)
@click.option(
    "--register/--no-register",
    default=True,
    help="Automatically register found repositories",
)
def discover(search_paths: tuple, register: bool):
    """Discover git repositories in given paths."""
    try:
        registry = RepositoryRegistry()

        # Expand paths
        paths = []
        for path in search_paths:
            expanded = Path(path).expanduser().resolve()
            if expanded.exists():
                paths.append(str(expanded))
            else:
                click.echo(click.style(f"Warning: Path does not exist: {path}", fg="yellow"))

        if not paths:
            click.echo(click.style("✗ No valid paths provided", fg="red"), err=True)
            sys.exit(1)

        click.echo(f"Searching for repositories in {len(paths)} path(s)...")

        # Discover repositories
        discover = cast(Any, registry).discover_repositories
        discovered = discover(paths)

        if not discovered:
            click.echo("No git repositories found.")
            return

        click.echo(f"\nFound {len(discovered)} repository(ies):")

        registered_count = 0
        for repo_path in discovered:
            repo_name = Path(repo_path).name

            # Check if already registered
            existing = registry.get_repository_by_path(repo_path)
            if existing:
                click.echo(f"  ✓ {repo_name} (already registered)")
                continue

            if register:
                try:
                    repo_id = registry.register_repository(repo_path)
                    click.echo(
                        click.style(
                            f"  ✓ {repo_name} (registered as {repo_id[:8]}...)",
                            fg="green",
                        )
                    )
                    registered_count += 1
                except Exception as e:
                    click.echo(click.style(f"  ✗ {repo_name} (failed: {e})", fg="red"))
            else:
                click.echo(f"  - {repo_name} at {repo_path}")

        if register and registered_count > 0:
            click.echo(f"\nRegistered {registered_count} new repository(ies)")
            click.echo("Run 'mcp-index repository list -v' to inspect readiness across repos")
            click.echo(
                "Run 'mcp-index artifact workspace-status' to see local-first artifact/runtime readiness"
            )

    except Exception as e:
        click.echo(click.style(f"✗ Discovery failed: {e}", fg="red"), err=True)
        sys.exit(1)


@repository.command()
@click.option("--all", "watch_all", is_flag=True, help="Watch all registered repositories")
@click.option("--daemon", is_flag=True, help="Run as background daemon")
def watch(watch_all: bool, daemon: bool):
    """Start watching repositories for changes."""
    try:
        registry = RepositoryRegistry()
        store_registry = StoreRegistry.for_registry(registry)
        repo_resolver = RepoResolver(registry, store_registry)

        if not watch_all:
            click.echo(
                click.style("✗ Please specify --all to watch all repositories", fg="red"),
                err=True,
            )
            click.echo("Individual repository watching coming soon")
            sys.exit(1)

        # Create components
        dispatcher = EnhancedDispatcher(
            semantic_search_enabled=reload_settings().semantic_search_enabled
        )
        index_manager = GitAwareIndexManager(
            registry,
            dispatcher,
            repo_resolver=repo_resolver,
            store_registry=store_registry,
        )
        artifact_manager = CommitArtifactManager()

        # Create watcher
        watcher = MultiRepositoryWatcher(
            registry=registry,
            dispatcher=dispatcher,
            index_manager=index_manager,
            artifact_manager=artifact_manager,
            repo_resolver=repo_resolver,
        )

        click.echo("Starting multi-repository watcher...")

        # Start watching
        watcher.start_watching_all()

        # Get status
        status = watcher.get_status()
        click.echo(f"Watching {status['watching']} repository(ies)")

        if daemon:
            click.echo("Running as daemon. Press Ctrl+C to stop.")
            # Compares with the indexed commit, as in the servers: also finds a commit
            # made before the start and repeats a failed build.
            ref_poller = RefPoller(registry, index_manager, dispatcher, repo_resolver)
            ref_poller.start()
            try:
                import time

                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                click.echo("\nStopping watcher...")
                # Without this, stop() waits until a running build is finished.
                index_manager.request_shutdown()
                ref_poller.stop()
                watcher.stop_watching_all()
        else:
            click.echo("Watcher started. Run with --daemon to keep running.")

    except Exception as e:
        click.echo(click.style(f"✗ Watch failed: {e}", fg="red"), err=True)
        sys.exit(1)


_GIT_HOOKS = ("post-commit", "pre-push", "post-checkout", "post-merge")
_HOOK_SOURCES = Path(__file__).parent.parent.parent / "mcp-index-kit" / "hooks"
# The suffix install-hooks.sh gives a backup, plus a counter for the same second.
_HOOK_BACKUP_SUFFIX = re.compile(r"\.backup\.\d{8}_\d{6}(_\d+)?")


def _hooks_path_setting() -> Optional[tuple[str, str]]:
    """Return the scope and value of core.hooksPath, or None when it is not set."""
    result = subprocess.run(
        ["git", "config", "--show-scope", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        return None
    scope, _, value = result.stdout.removesuffix("\n").partition("\t")
    return scope, value


def _unset_hooks_path_command(scope: str) -> str:
    # Without a flag git changes only the repository's own setting.
    flag = f"--{scope} " if scope in {"global", "system", "worktree"} else ""
    return f"git config {flag}--unset core.hooksPath"


def _git_hooks_dir() -> tuple[Path, bool]:
    """Return the hooks folder git uses here, and whether it is in the worktree.

    Refuse a folder outside this repository, such as a global core.hooksPath: a
    change there would also stop the user's hooks in other repositories.
    """

    def rev_parse(*args: str, cwd: Optional[Path] = None) -> str:
        result = subprocess.run(
            ["git", "rev-parse", *args], cwd=cwd, capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            raise RuntimeError(f"Not in a git repository: {result.stderr.strip()}")
        return result.stdout.removesuffix("\n")

    top_level = Path(rev_parse("--show-toplevel"))
    setting = _hooks_path_setting()
    if setting is not None and not setting[1]:
        raise RuntimeError(
            "core.hooksPath is empty, so git runs no hooks. Nothing was changed. Run "
            f"`{_unset_hooks_path_command(setting[0])}` first"
        )
    # A relative core.hooksPath is relative to the top of the worktree.
    hooks_dir = top_level / rev_parse("--git-path", "hooks", cwd=top_level)
    common_dir = top_level / rev_parse("--git-common-dir", cwd=top_level)
    resolved = hooks_dir.resolve()
    in_git_dir = resolved.is_relative_to(common_dir.resolve())
    if (
        not in_git_dir
        and not resolved.is_relative_to(top_level.resolve())
        and not _is_hook_source_dir(hooks_dir)
    ):
        raise RuntimeError(
            f"git uses the hooks folder {hooks_dir}, which is outside this worktree and its git "
            "folder. Other repositories may use it too, so nothing was changed. Check "
            "core.hooksPath with `git config --show-origin core.hooksPath`"
        )
    return hooks_dir, not in_git_dir


def _is_hook_source_dir(hooks_dir: Path) -> bool:
    """True when git runs the shipped hook files themselves, from this or another checkout."""
    return hooks_dir.is_dir() and (
        hooks_dir.resolve().parts[-2:] == ("mcp-index-kit", "hooks")
        or (_HOOK_SOURCES.is_dir() and hooks_dir.samefile(_HOOK_SOURCES))
    )


@contextmanager
def _hooks_dir_lock(hooks_dir: Path) -> Iterator[None]:
    """Let one init-hooks run at a time change the folder. This creates no lock file."""
    fd = os.open(hooks_dir, os.O_RDONLY)
    try:
        # Some network filesystems cannot lock a folder.
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _is_mcp_index_hook(path: Path) -> bool:
    """Recognise a hook we installed by its header, which every version has on line 2."""
    try:
        with path.open("rb") as hook:
            hook.readline()
            return hook.readline().startswith(b"# MCP Index ")
    except OSError:
        return False


def _set_hook_aside(target: Path) -> Path:
    """Move a hook to a new backup. A move also keeps a symlink and its target intact."""
    base = f"{target.name}.backup.{datetime.now():%Y%m%d_%H%M%S}"
    backup = target.with_name(base)
    count = 0
    while True:
        try:
            # Claim the name first: a move alone would replace a backup made meanwhile.
            backup.touch(exist_ok=False)
            break
        except FileExistsError:
            count += 1
            backup = target.with_name(f"{base}_{count}")
    # Never delete the backup on an error: the move may have happened already, and
    # _newest_hook_backup ignores a name that was only claimed.
    target.replace(backup)
    return backup


def _newest_hook_backup(target: Path) -> Optional[Path]:
    """Return the user's latest backed-up hook, ignoring our own and names only claimed."""
    backups = [
        path
        for path in target.parent.glob(f"{target.name}.backup.*")
        if _HOOK_BACKUP_SUFFIX.fullmatch(path.name.removeprefix(target.name))
        and path.lstat().st_size > 0
        and not _is_mcp_index_hook(path)
    ]
    # Date, time and counter as numbers.
    return max(
        backups,
        key=lambda path: [
            int(number) for number in re.findall(r"\d+", path.name.removeprefix(target.name))
        ],
        default=None,
    )


def _is_unmodified_hook(source: Path, target: Path) -> bool:
    return (
        source.is_file()
        and _is_mcp_index_hook(target)
        and target.read_bytes() == source.read_bytes()
    )


def _install_hook(source: Path, target: Path) -> None:
    # Prepare the copy first, so a failed copy leaves the existing hook in place.
    staged = target.with_name(f".{target.name}.mcp-index-{os.getpid()}")
    try:
        shutil.copy2(source, staged)
        staged.chmod(staged.stat().st_mode | stat.S_IEXEC)
        if os.path.lexists(target) and not _is_unmodified_hook(source, target):
            ours = _is_mcp_index_hook(target)
            backup = _set_hook_aside(target)
            if ours:
                note = (
                    f"your copy differs from this version and no longer runs; kept as {backup.name}, "
                    "and --disable does not restore it"
                )
            else:
                note = (
                    f"your existing hook no longer runs and was backed up to {backup.name}; "
                    "--disable restores it"
                )
            click.echo(click.style(f"  ⚠ {target.name}: {note}", fg="yellow"))
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    click.echo(click.style(f"  ✓ Installed {target.name}", fg="green"))


def _remove_hook(source: Path, target: Path) -> None:
    restored = _newest_hook_backup(target)
    if not os.path.lexists(target):
        if restored is not None:
            click.echo(
                click.style(
                    f"  ⚠ {target.name}: no hook is installed, but your backup {restored.name} "
                    f"exists. Rename it to {target.name} to use it again",
                    fg="yellow",
                )
            )
        return
    if not _is_mcp_index_hook(target):
        click.echo(f"  {target.name}: not an MCP Index hook, left unchanged")
        return
    if _is_unmodified_hook(source, target):
        target.unlink()
        click.echo(click.style(f"  ✓ Removed {target.name}", fg="green"))
    else:
        # It may hold the user's own edits, so keep it.
        backup = _set_hook_aside(target)
        click.echo(click.style(f"  ✓ Disabled {target.name}, kept as {backup.name}", fg="green"))
    if restored is not None:
        restored.rename(target)
        click.echo(click.style(f"  ✓ Restored your {target.name} from {restored.name}", fg="green"))


@repository.command()
@click.option("--enable/--disable", "enable", default=True, help="Enable or disable git hooks")
def init_hooks(enable: bool):
    """Install git hooks for automatic index synchronization.

    Hooks from other tools are backed up on install and restored by --disable.
    """
    try:
        hooks_dir, in_worktree = _git_hooks_dir()
        if _is_hook_source_dir(hooks_dir):
            setting = _hooks_path_setting()
            turn_off = (
                f"run `{_unset_hooks_path_command(setting[0])}`"
                if setting is not None
                else f"remove the link {hooks_dir}"
            )
            click.echo(
                f"Git runs the MCP Index hooks straight from the checkout: {hooks_dir}\n"
                f"Nothing was changed. To turn them off, {turn_off}.",
                err=not enable,
            )
            # The hooks are active: that is what --enable asks for, but not --disable.
            sys.exit(0 if enable else 1)

        if enable:
            missing = [name for name in _GIT_HOOKS if not (_HOOK_SOURCES / name).is_file()]
            if missing:
                raise RuntimeError(
                    f"this installation does not include the hook files ({', '.join(missing)}); "
                    "nothing was changed. Run the command from a source checkout"
                )
            click.echo(f"Installing git hooks in {hooks_dir}...")
            hooks_dir.mkdir(parents=True, exist_ok=True)
            with _hooks_dir_lock(hooks_dir):
                for hook_name in _GIT_HOOKS:
                    _install_hook(_HOOK_SOURCES / hook_name, hooks_dir / hook_name)

            if in_worktree:
                click.echo(
                    "  This folder is in your worktree: do not commit these files by accident."
                )

            click.echo("\nGit hooks installed. Index will now sync automatically on:")
            click.echo("  - commit: Update index incrementally")
            click.echo("  - push: Upload index artifacts")
            click.echo("  - checkout/merge: Check for index updates")

        else:
            click.echo(f"Removing MCP Index git hooks from {hooks_dir}...")
            if hooks_dir.is_dir():
                with _hooks_dir_lock(hooks_dir):
                    for hook_name in _GIT_HOOKS:
                        _remove_hook(_HOOK_SOURCES / hook_name, hooks_dir / hook_name)

            click.echo("\nMCP Index git hooks removed. Manual index management required.")

    except Exception as e:
        action = "installation" if enable else "removal"
        click.echo(click.style(f"✗ Hook {action} failed: {e}", fg="red"), err=True)
        sys.exit(1)
