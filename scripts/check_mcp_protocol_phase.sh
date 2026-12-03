#!/usr/bin/env bash
set -euo pipefail
phase=${1:-}
mode=${2:-}
if [[ ( $phase != WIRE && $phase != TOOLS && $phase != TASKS && $phase != MEASURE && $phase != CLAIMS ) || $# -gt 2 ||
      ( $# == 2 && ! ( ( $phase == TOOLS && $mode == --selected ) ||
                      ( $phase == MEASURE && $mode == --collect-measure-storage ) ||
                      ( $phase == CLAIMS && $mode == --interim ) ) ) ]]; then
    printf '%s\n' 'Expected WIRE, TOOLS [--selected], TASKS, MEASURE [--collect-measure-storage], or CLAIMS [--interim]' >&2
    exit 2
fi
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
python=${MCP_PROTOCOL_VERIFIER_PYTHON:?}
if [[ $python != /* || ! -x $python ]]; then
    printf '%s\n' 'Expected an absolute verifier interpreter' >&2
    exit 2
fi
if [[ $1 == TOOLS ]]; then
    tools_root=${MCP_TOOLS_EVIDENCE_ROOT:?}
    tools_manifest=${MCP_TOOLS_RUN_MANIFEST:?}
    export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512
    export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
    export PYTEST_ADDOPTS= PYTEST_PLUGINS= PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
    unset PYTHONPATH PYTHONHOME
    export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
    receipt=("$python" scripts/protocol_receipts.py)
    "${receipt[@]}" preflight --phase TOOLS --manifest "$tools_manifest" --root "$tools_root"
    if ! (set -o noclobber; : > "$tools_root/driver.started"); then
        printf '%s\n' 'TOOLS evidence root has already been used' >&2
        exit 1
    fi
    tools_scratch=$(mktemp -d "$tools_root/pytest-scratch.XXXXXXXX")
    clean_tools_scratch() {
        local status=$?
        if [[ -d $tools_scratch ]]; then
            "${receipt[@]}" clean-pytest --phase TOOLS --manifest "$tools_manifest" \
                --root "$tools_root" --scratch "$tools_scratch" || status=1
        fi
        "${receipt[@]}" audit --phase TOOLS --manifest "$tools_manifest" --root "$tools_root" || status=1
        exit "$status"
    }
    trap clean_tools_scratch EXIT
    tools_pytest=("$python" -m pytest -c pytest.ini --confcutdir=tests -o addopts= -o log_cli=false
        --no-cov --tb=no --show-capture=no -p no:xdist -p no:cacheprovider
        -p pytest_cov.plugin -p pytest_asyncio.plugin -p pytest_timeout
        -p tests.mcp_protocol_case_report -q)
    if ! env -u MCP_PROTOCOL_RUN_MANIFEST MCP_PROTOCOL_PHASE=TOOLS MCP_PROTOCOL_CHECKPOINT=after-tools \
        MCP_PROTOCOL_EVIDENCE_ROOT="$tools_root" MCP_TOOLS_RUN_MANIFEST="$tools_manifest" \
        TMPDIR="$tools_scratch" TEMP="$tools_scratch" TMP="$tools_scratch" \
        PYTEST_DEBUG_TEMPROOT="$tools_scratch" ARTIFACT_LOCAL_CACHE_DIR="$tools_scratch/artifacts" \
        XDG_CACHE_HOME="$tools_scratch/cache" XDG_STATE_HOME="$tools_scratch/state" \
        "${tools_pytest[@]}" tests/test_mcp_tool_output_matrix.py tests/test_mcp_packaged_effects.py \
        tests/smoke/test_mcp_pmcp_consumer.py \
        tests/test_mcp_protocol_receipts.py tests/test_mcp2_stdio_wire.py \
        tests/docs/test_mcpmeta_tool_metadata_contract.py tests/docs/test_mcpstruct_call_tool_contract.py \
        tests/test_stdio_tool_descriptions.py tests/test_tool_schema_handler_parity.py \
        tests/test_mcpauth_stdio_contract.py tests/test_mcptasks_reindex.py \
        tests/test_mcptasks_write_summaries.py tests/test_issue_145_serve_during_rebuild.py \
        tests/docs/test_mcpeval_surface_matrix.py tests/docs/test_mcpeval_evidence_contract.py \
        tests/docs/test_mcpeval_prompt_pack.py >/dev/null 2>&1; then
        printf '%s\n' 'TOOLS pytest failed' >&2
        exit 1
    fi
    "${receipt[@]}" clean-pytest --phase TOOLS --manifest "$tools_manifest" \
        --root "$tools_root" --scratch "$tools_scratch"
    if [[ ${2:-} == --selected ]]; then
        "${receipt[@]}" project --phase TOOLS --manifest "$tools_manifest" --root "$tools_root"
        "${receipt[@]}" verify --phase TOOLS --manifest "$tools_manifest" --root "$tools_root"
        exit 0
    fi
    supplement_args=()
    if [[ -n ${MCP_TOOLS_SUPPLEMENT_GATEWAY_EXECUTABLE:-} || -n ${MCP_TOOLS_SUPPLEMENT_GATEWAY_WHEEL:-} ]]; then
        supplement_args=(
            --supplement-gateway-executable "${MCP_TOOLS_SUPPLEMENT_GATEWAY_EXECUTABLE:?}"
            --supplement-gateway-wheel "${MCP_TOOLS_SUPPLEMENT_GATEWAY_WHEEL:?}"
        )
    fi
    "${receipt[@]}" project-full --phase TOOLS --manifest "$tools_manifest" --root "$tools_root" \
        "${supplement_args[@]}"
    "${receipt[@]}" verify-full --phase TOOLS --manifest "$tools_manifest" --root "$tools_root" \
        "${supplement_args[@]}"
    exit 0
fi
if [[ $phase == TASKS ]]; then
    export MCP_PROTOCOL_RUN_MANIFEST=${MCP_TASKS_RUN_MANIFEST:?}
    export MCP_PROTOCOL_EVIDENCE_ROOT=${MCP_TASKS_EVIDENCE_ROOT:?}
    export MCP_PROTOCOL_CHECKPOINT=after-tasks
    unset MCP_TOOLS_RUN_MANIFEST
fi
root=${MCP_PROTOCOL_EVIDENCE_ROOT:?}
manifest=${MCP_PROTOCOL_RUN_MANIFEST:?}
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512
export MCP_PROTOCOL_PHASE="$phase"
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export PYTEST_ADDOPTS= PYTEST_PLUGINS=
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
receipt=("$python" scripts/protocol_receipts.py)
run() {
    local label=$1
    shift
    if "$@" >/dev/null 2>&1; then
        printf '%s %s passed\n' "$phase" "$label"
    else
        printf '%s %s failed\n' "$phase" "$label" >&2
        return 1
    fi
}
if [[ $phase == CLAIMS ]]; then
    claims_mode=final
    if [[ $mode == --interim ]]; then
        claims_mode=interim
    fi
    unset MCP_PROTOCOL_CHECKPOINT MCP_TOOLS_RUN_MANIFEST MCP_TASKS_RUN_MANIFEST MCP_PROTOCOL_MEASURE_MODE
    claims_args=(--phase CLAIMS --mode "$claims_mode" --manifest "$manifest" --root "$root")
    available=$("${receipt[@]}" start-claims "${claims_args[@]}")
    export MCP_CLAIMS_REPORT_MANIFEST="$manifest" MCP_CLAIMS_REPORT_ROOT="$root"
    export MCP_CLAIMS_MODE="$claims_mode"
    claims_pytest() {
        local group=$1 read_manifest=$2 read_root=$3 scratch status=0
        shift 3
        scratch=$(mktemp -d "$root/pytest-scratch.XXXXXXXX") || return
        run "$group" env MCP_PROTOCOL_RUN_MANIFEST="$read_manifest" \
            MCP_PROTOCOL_EVIDENCE_ROOT="$read_root" MCP_PROTOCOL_PYTEST_INVOCATION="$group" \
            TMPDIR="$scratch" TEMP="$scratch" TMP="$scratch" PYTEST_DEBUG_TEMPROOT="$scratch" \
            ARTIFACT_LOCAL_CACHE_DIR="$scratch/artifacts" XDG_CACHE_HOME="$scratch/cache" \
            XDG_STATE_HOME="$scratch/state" "${pytest[@]}" "$@" || status=1
        rm -r -- "$scratch" || status=1
        return "$status"
    }
    pytest=("$python" -m pytest -c pytest.ini --confcutdir=tests -o addopts= -o log_cli=false
        --no-cov --tb=no --show-capture=no -p no:xdist -p no:cacheprovider
        -p pytest_cov.plugin -p pytest_asyncio.plugin -p pytest_timeout
        -p tests.mcp_protocol_case_report -q)
    if [[ $claims_mode == final ]]; then
        if timeout --signal=TERM --kill-after=15s 5m "$python" - "$manifest" <<'PYTHON'
import json
import os
from pathlib import Path
import sys

manifest = json.loads(Path(sys.argv[1]).read_bytes())
if manifest["replay"] is not None:
    path = Path(manifest["replay"]["manifest"])
    replay = json.loads(path.read_bytes())
    os.environ.update(
        MCP_PROTOCOL_RUN_MANIFEST=str(path),
        MCP_PROTOCOL_EVIDENCE_ROOT=str(path.parent),
        MCP_PROTOCOL_WHEEL=replay["wheel"],
        MCP_PROTOCOL_WHEEL_SHA256=replay["wheel_sha256"],
        MCP_PROTOCOL_INSTALL_ROOT=replay["install_root"],
    )
    os.execv(sys.executable, [
        sys.executable, "scripts/release_smoke.py", "--wheel", "--protocol-only",
        "--protocol-phase", "CLAIMS", "--wheel-path", replay["wheel"],
        "--wheel-sha256", replay["wheel_sha256"], "--install-root", replay["install_root"],
        "--wire-receipt", str(path.parent / "wire.json"),
    ])
PYTHON
        then
            printf '%s\n' 'CLAIMS installed stage finished'
        else
            printf '%s\n' 'CLAIMS installed replay failed' >&2
        fi
        replay_env=$("$python" - "$manifest" <<'PYTHON'
from pathlib import Path
import sys
from scripts import protocol_receipts as receipts

binding = receipts.load(Path(sys.argv[1]))["replay"]
if binding is not None:
    replay = receipts.load(Path(binding["manifest"]))
    for key in ("wheel", "wheel_sha256", "install_root"):
        print(replay[key])
PYTHON
        )
        if [[ -n $replay_env ]]; then
            mapfile -t replay_settings <<< "$replay_env"
            export MCP_PROTOCOL_WHEEL="${replay_settings[0]}"
            export MCP_PROTOCOL_WHEEL_SHA256="${replay_settings[1]}"
            export MCP_PROTOCOL_INSTALL_ROOT="${replay_settings[2]}"
        fi
    fi
    claims_pytest claims-docs "$manifest" "$root" \
        tests/docs/test_mcpbase_baseline_audit.py tests/docs/test_mcpeval_surface_matrix.py \
        tests/docs/test_mcpeval_evidence_contract.py tests/docs/test_mcpeval_prompt_pack.py \
        tests/docs/test_mcpauth_surface_alignment.py tests/docs/test_mcptasks_protocol_contract.py \
        tests/docs/test_mcp_measure_note.py::test_measure_note_rejects_edited_claims
    if [[ $available == measure-original ]]; then
        measure_root=$("$python" -c 'import json, sys; from pathlib import Path; print(Path(json.load(open(sys.argv[1]))["originals"]["measure"]) / "evidence")' "$manifest")
        claims_pytest claims-docs-measure-original "$measure_root/run.json" "$measure_root" \
            tests/docs/test_mcp_measure_note.py::test_measure_note_requires_ready_scoped_baseline
    fi
    if [[ $claims_mode == final ]]; then
        group_inventory=$("$python" -c 'from scripts.protocol_receipts import CLAIMS_FINAL_SELECTORS; print("\n".join(" ".join((name, *selectors)) for name, selectors in CLAIMS_FINAL_SELECTORS.items()))')
        while read -r -a group; do
            claims_pytest "${group[0]}" "$manifest" "$root" "${group[@]:1}" || continue
        done <<< "$group_inventory"
    fi
    "$python" - <<'PYTHON'
import os
from pathlib import Path
from scripts import protocol_receipts as receipts

root = Path(os.environ["MCP_CLAIMS_REPORT_ROOT"])
manifest = Path(os.environ["MCP_CLAIMS_REPORT_MANIFEST"])
try:
    mode = os.environ["MCP_CLAIMS_MODE"]
    inventory = receipts.reconcile_claims(manifest, root, mode)
    receipts.publish(root / "compatibility.json", inventory)
    receipts.audit_outputs(root, private_paths=(root, Path.cwd(), manifest))
    if mode == "final":
        measure = inventory["verified_originals"].get("measure")
        receipts.require(measure is not None, "claims_measure_original_missing")
        receipts.require(measure["disposition"] != "open", "measure_client_open")
        receipts.require(inventory["final_disposition"] != "open", "claims_final_open")
except receipts.ReceiptError as exc:
    raise SystemExit(f"CLAIMS receipt rejected ({exc})") from None
PYTHON
    exit 0
fi
audit() {
    local status=$?
    "${receipt[@]}" audit --phase "$phase" --manifest "$manifest" --root "$root" || status=1
    exit "$status"
}
trap audit EXIT
"${receipt[@]}" preflight --phase "$phase" --manifest "$manifest" --root "$root"
receipt_args=(--phase "$phase" --manifest "$manifest" --root "$root")
run_pytest() {
    local name=$1 status=0 scratch
    shift
    scratch=$(mktemp -d "$root/pytest-scratch.XXXXXXXX") || return
    run "$name" env TMPDIR="$scratch" TEMP="$scratch" TMP="$scratch" \
        PYTEST_DEBUG_TEMPROOT="$scratch" ARTIFACT_LOCAL_CACHE_DIR="$scratch/artifacts" \
        XDG_CACHE_HOME="$scratch/cache" XDG_STATE_HOME="$scratch/state" \
        MCP_PROTOCOL_PYTEST_INVOCATION="$name" "${pytest[@]}" "$@" || status=1
    "${receipt[@]}" clean-pytest "${receipt_args[@]}" \
        --scratch "$scratch" || status=1
    return "$status"
}
pytest=("$python" -m pytest -c pytest.ini --confcutdir=tests -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no
    -p no:xdist -p no:cacheprovider -p pytest_cov.plugin -p pytest_asyncio.plugin -p pytest_timeout
    -p tests.mcp_protocol_case_report -q)
if [[ $phase == TASKS ]]; then
    (set -o noclobber; : > "$root/driver.started")
    run_pytest task-races tests/test_mcp_task_registry_settlement.py \
        tests/test_mcp_task_result_contract.py tests/test_mcp2_stdio_wire.py \
        tests/test_mcpauth_stdio_contract.py
    run_pytest legacy-storage tests/test_mcptasks_reindex.py \
        tests/test_mcptasks_write_summaries.py tests/test_issue_145_serve_during_rebuild.py
    run_pytest installed-tools-matrix tests/test_mcp_tool_output_matrix.py \
        tests/test_mcp_packaged_effects.py
    run_pytest pmcp-after-tasks tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_after_tasks_checkpoint
    run_pytest task-controls tests/test_mcp_protocol_receipts.py
    run_pytest task-docs tests/docs/test_mcptasks_protocol_contract.py \
        tests/docs/test_mcpeval_surface_matrix.py tests/docs/test_mcpeval_evidence_contract.py
    "${receipt[@]}" project "${receipt_args[@]}"
    "${receipt[@]}" verify-task-controls "${receipt_args[@]}"
    "${receipt[@]}" verify "${receipt_args[@]}"
    exit 0
fi
if [[ $phase == MEASURE ]]; then
    storage=tests/test_mcp_sync_cancellation.py
    if [[ $mode == --collect-measure-storage ]]; then
        [[ ! -e "$root/july-storage.json" && ! -L "$root/july-storage.json" ]]
        [[ ! -e "$root/driver.started" && ! -L "$root/driver.started" ]]
        (set -o noclobber; : > "$root/storage.started")
        export MCP_PROTOCOL_MEASURE_MODE=original
        run_pytest measure-storage "$storage"
        "${receipt[@]}" check-storage-original "${receipt_args[@]}"
        exit
    fi
    "${receipt[@]}" start-measure "${receipt_args[@]}"
    export MCP_PROTOCOL_MEASURE_MODE=replay
    status=0
    run_pytest measure-storage "$storage" || status=1
    run_pytest measure-controls tests/test_mcp_protocol_receipts.py \
        tests/test_mcp_client_progress_collector.py || status=1
    run_pytest measure-docs tests/docs/test_mcp_measure_note.py \
        tests/docs/test_mcpeval_surface_matrix.py tests/docs/test_mcpeval_evidence_contract.py || status=1
    "$python" scripts/validate_mcp_measure_note.py --manifest "$manifest" --root "$root" \
        --doc docs/status/MCP_COMPATIBILITY_EVALUATION.md || status=1
    "${receipt[@]}" verify "${receipt_args[@]}" || status=1
    exit "$status"
fi
shopt -s nullglob
existing=("$root"/pytest-*.json)
if [[ -e "$root/wire.json" || -L "$root/wire.json" || ${#existing[@]} != 0 ]]; then
    printf '%s\n' 'WIRE evidence root has existing receipts' >&2
    exit 1
fi
if ! (set -o noclobber; : > "$root/driver.started"); then
    printf '%s\n' 'WIRE evidence root has already been used' >&2
    exit 1
fi
run_pytest development tests/test_mcp2_stdio_wire.py tests/smoke/test_mcpeval_sdk_surface.py
run_pytest documentation tests/docs/test_mcpbase_baseline_audit.py
run packaged "$python" scripts/release_smoke.py \
    --wheel --wheel-path "${MCP_PROTOCOL_WHEEL:?}" --wheel-sha256 "${MCP_PROTOCOL_WHEEL_SHA256:?}" \
    --install-root "${MCP_PROTOCOL_INSTALL_ROOT:?}" --protocol-only --wire-receipt "$root/wire.json"
run_pytest controls tests/test_mcp_protocol_receipts.py
"${receipt[@]}" verify --phase WIRE --manifest "$manifest" --root "$root"
