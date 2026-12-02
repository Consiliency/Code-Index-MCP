#!/usr/bin/env bash
set -euo pipefail
phase=${1:-}
mode=${2:-}
if [[ ( $phase != WIRE && $phase != MEASURE ) || $# -gt 2 ||
    ( $# == 2 && ( $phase != MEASURE || $mode != --collect-measure-storage ) ) ]]; then
    printf '%s\n' 'Expected WIRE or MEASURE [--collect-measure-storage]' >&2
    exit 2
fi
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
python=${MCP_PROTOCOL_VERIFIER_PYTHON:?}
root=${MCP_PROTOCOL_EVIDENCE_ROOT:?}
manifest=${MCP_PROTOCOL_RUN_MANIFEST:?}
if [[ $python != /* || ! -x $python ]]; then
    printf '%s\n' 'Expected an absolute verifier interpreter' >&2
    exit 2
fi
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512
export MCP_PROTOCOL_PHASE="$phase"
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export PYTEST_ADDOPTS= PYTEST_PLUGINS=
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
receipt=("$python" scripts/protocol_receipts.py)
audit() {
    local status=$?
    "${receipt[@]}" audit --phase "$phase" --manifest "$manifest" --root "$root" || status=1
    exit "$status"
}
trap audit EXIT
"${receipt[@]}" preflight --phase "$phase" --manifest "$manifest" --root "$root"
receipt_args=(--phase "$phase" --manifest "$manifest" --root "$root")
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
    [[ -f "$root/storage.started" && ! -L "$root/storage.started" ]]
    (set -o noclobber; : > "$root/driver.started")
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
