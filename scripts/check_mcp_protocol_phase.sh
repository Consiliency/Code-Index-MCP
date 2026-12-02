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
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
receipt=("$python" scripts/protocol_receipts.py)
audit() {
    local status=$?
    "${receipt[@]}" audit --phase WIRE --manifest "$manifest" --root "$root" || status=1
    exit "$status"
}
trap audit EXIT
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
run_pytest() {
    local name=$1 status=0 scratch
    shift
    scratch=$(mktemp -d "$root/pytest-scratch.XXXXXXXX") || return
    run "$name" env TMPDIR="$scratch" TEMP="$scratch" TMP="$scratch" \
        PYTEST_DEBUG_TEMPROOT="$scratch" ARTIFACT_LOCAL_CACHE_DIR="$scratch/artifacts" \
        XDG_CACHE_HOME="$scratch/cache" XDG_STATE_HOME="$scratch/state" \
        MCP_PROTOCOL_PYTEST_INVOCATION="$name" "${pytest[@]}" "$@" || status=1
    "${receipt[@]}" clean-pytest --phase WIRE --manifest "$manifest" --root "$root" \
        --scratch "$scratch" || status=1
    return "$status"
}
pytest=("$python" -m pytest -c pytest.ini --confcutdir=tests -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no
    -p no:xdist -p no:cacheprovider -p pytest_cov.plugin -p pytest_asyncio.plugin -p pytest_timeout
    -p tests.mcp_protocol_case_report -q)
run_pytest development tests/test_mcp2_stdio_wire.py tests/smoke/test_mcpeval_sdk_surface.py
run_pytest documentation tests/docs/test_mcpbase_baseline_audit.py
run packaged "$python" scripts/release_smoke.py \
    --wheel --wheel-path "${MCP_PROTOCOL_WHEEL:?}" --wheel-sha256 "${MCP_PROTOCOL_WHEEL_SHA256:?}" \
    --install-root "${MCP_PROTOCOL_INSTALL_ROOT:?}" --protocol-only --wire-receipt "$root/wire.json"
run_pytest controls tests/test_mcp_protocol_receipts.py
"${receipt[@]}" verify --phase WIRE --manifest "$manifest" --root "$root"
