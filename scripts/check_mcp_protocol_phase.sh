#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 || $1 != WIRE ]]; then
    printf '%s\n' 'Expected the implemented phase WIRE' >&2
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
export MCP_PROTOCOL_PHASE=WIRE
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export PYTEST_ADDOPTS= PYTEST_PLUGINS=
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
receipt=("$python" scripts/protocol_receipts.py)
"${receipt[@]}" preflight --phase WIRE --manifest "$manifest" --root "$root"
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
audit() {
    local status=$?
    "${receipt[@]}" audit --phase WIRE --manifest "$manifest" --root "$root" || status=1
    exit "$status"
}
trap audit EXIT
run() {
    local label=$1
    shift
    if "$@" >/dev/null 2>&1; then
        printf 'WIRE %s passed\n' "$label"
    else
        printf 'WIRE %s failed\n' "$label" >&2
        return 1
    fi
}
pytest=("$python" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no
    -p no:xdist -p no:cacheprovider -p tests.mcp_protocol_case_report -q)
run development env MCP_PROTOCOL_PYTEST_INVOCATION=development "${pytest[@]}" tests/test_mcp2_stdio_wire.py tests/smoke/test_mcpeval_sdk_surface.py
run documentation env MCP_PROTOCOL_PYTEST_INVOCATION=documentation "${pytest[@]}" tests/docs/test_mcpbase_baseline_audit.py
run packaged timeout --signal=TERM --kill-after=15s 5m "$python" scripts/release_smoke.py \
    --wheel --wheel-path "${MCP_PROTOCOL_WHEEL:?}" --wheel-sha256 "${MCP_PROTOCOL_WHEEL_SHA256:?}" \
    --install-root "${MCP_PROTOCOL_INSTALL_ROOT:?}" --protocol-only --wire-receipt "$root/wire.json"
run controls env MCP_PROTOCOL_PYTEST_INVOCATION=controls "${pytest[@]}" tests/test_mcp_protocol_receipts.py
"${receipt[@]}" verify --phase WIRE --manifest "$manifest" --root "$root"
