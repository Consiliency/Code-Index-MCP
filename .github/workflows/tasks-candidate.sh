#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH="$(dirname "$BASE_PYTHON"):$HOME/.local/bin:/usr/bin:/bin"
export UV_CONCURRENT_BUILDS=2 UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=2
export CARGO_BUILD_JOBS=2 MAKEFLAGS=-j2
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512 PYTHON_DOTENV_DISABLED=1
export MCP_SKIP_PLUGIN_PREINDEX=true
private="$RUNNER_TEMP/tasks-private"
export_root="$RUNNER_TEMP/tasks-export"
mkdir -m 700 "$private" "$export_root"
stage=admission
exec 3>&2
trap 'printf "TASKS candidate %s failed (line %s)\n" "$stage" "$LINENO" >&3' ERR
cg="/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)"
{
    printf 'owner=%s host=%s job=%s pid=%s\n' "$(id -un)" "$(hostname)" "$GITHUB_RUN_ID" "$$"
    free -h
    cat /proc/loadavg /proc/pressure/memory
    nproc
    cat "$cg/memory.current"
    test "$(cat "$cg/memory.max")" = 4294967296
    test "$(cat "$cg/memory.swap.max")" = 0
    test "$(cat "$cg/cpu.max")" = '200000 100000'
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
    awk '/SwapTotal:/{total=$2}/SwapFree:/{free=$2}END{exit !(total==0 || free>=total/2)}' /proc/meminfo
    capacity_deadline=$((SECONDS + 90))
    until awk -v cores="$(nproc)" '{exit !($1 <= cores)}' /proc/loadavg; do
        (( SECONDS < capacity_deadline )) || exit 1
        sleep 10
    done
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
} > "$private/admission.log" 2>&1
cp "$private/admission.log" "$export_root/admission.log"
stage=checkout
revision="$(git -C "$GITHUB_WORKSPACE" rev-parse HEAD^)"
git -C "$GITHUB_WORKSPACE" fetch --depth=1 --no-tags origin 9e19389420522720bf0a1a9c342637da6773e601 > "$private/checkout.log" 2>&1
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/verifier" "$revision" >> "$private/checkout.log" 2>&1
cd "$private/verifier"
stage=setup
"$BASE_PYTHON" -m pip install uv > "$private/setup.log" 2>&1
timeout --signal=TERM --kill-after=30s 20m uv sync --locked --extra dev --python "$BASE_PYTHON" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_VERIFIER_PYTHON="$PWD/.venv/bin/python"
export TREE_SITTER_LANGUAGE_PACK_CACHE_DIR="$private/grammars"
"$PWD/.venv/bin/mcp-index" grammars prefetch --language python --cache-dir "$TREE_SITTER_LANGUAGE_PACK_CACHE_DIR" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_INSTALL_ROOT="$private/install"
stage=provision
timeout --signal=TERM --kill-after=30s 20m "$MCP_PROTOCOL_VERIFIER_PYTHON" scripts/release_smoke.py --protocol-provision \
    --source-checkout "$PWD" --source-revision "$revision" \
    --install-root "$MCP_PROTOCOL_INSTALL_ROOT" > "$private/provision.log" 2>&1
stage=gateway
pmcp_wheel="$private/pmcp-3.0.3-py3-none-any.whl"
curl --fail --silent --show-error --location --max-time 45 https://files.pythonhosted.org/packages/05/fd/59b0a6d34162d4450d9548b012b9ec762b076d815273cfe6443f4b72547c/pmcp-3.0.3-py3-none-any.whl -o "$pmcp_wheel"
printf '%s  %s\n' e02ddaf3ad34b97f19cb3c7faa6c337129aa4f03d74815911a9aa01d4d325925 "$pmcp_wheel" | sha256sum -c --status
uv venv --python "$BASE_PYTHON" "$private/pmcp" > "$private/gateway.log" 2>&1
uv pip install --python "$private/pmcp/bin/python" "$pmcp_wheel" -r "$RUNNER_TEMP/tasks-tools/pmcp-dependencies.txt" >> "$private/gateway.log" 2>&1
export TASKS_GATEWAY_WHEEL="$pmcp_wheel" TASKS_GATEWAY_EXECUTABLE="$private/pmcp/bin/pmcp"
export MCP_TASKS_EVIDENCE_ROOT="$private/tasks"
export MCP_TASKS_RUN_MANIFEST="$MCP_TASKS_EVIDENCE_ROOT/run.json"
export MCP_PROTOCOL_WHEEL="$(find "$MCP_PROTOCOL_INSTALL_ROOT/wheel" -name '*.whl' -type f -print)"
export MCP_PROTOCOL_WHEEL_SHA256="$(sha256sum "$MCP_PROTOCOL_WHEEL" | cut -d' ' -f1)"
mkdir -m 700 "$MCP_TASKS_EVIDENCE_ROOT"
for name in pmcp-after-tools.json tool-outcomes.json pmcp-supplement-before.json; do
    install -m 600 "$RUNNER_TEMP/tasks-tools/$name" "$private/$name"
done
install -m 600 "$RUNNER_TEMP/tasks-before/pmcp-before.json" "$private/pmcp-before.json"
stage=manifest
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY'
import os, platform, secrets
from pathlib import Path
from scripts import protocol_receipts as receipts
root = Path(os.environ["MCP_TASKS_EVIDENCE_ROOT"])
install = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
record = receipts.load(install / "install.json")
fixtures = (
    "tests/test_mcp_task_registry_settlement.py", "tests/test_mcp_task_result_contract.py",
    "tests/test_mcptasks_reindex.py", "tests/test_mcptasks_write_summaries.py",
    "tests/smoke/test_mcp_pmcp_consumer.py", "tests/fixtures/mcp/2025-11-25.schema.json",
)
receipts.publish(Path(os.environ["MCP_TASKS_RUN_MANIFEST"]), {
    "schema": "mcp_protocol_run.v1", "phase": "TASKS", "nonce": secrets.token_hex(16),
    "owner": os.getuid(), "authority": "disposable_local_fixture",
    "verifier_revision": record["source_revision"], "source_revision": record["source_revision"],
    "source_checkout": str(Path.cwd()), "platform": [platform.system(), platform.machine()],
    "lock_sha256": record["lock_sha256"],
    "fixture_sha256": receipts.projection_digest({path: receipts.digest(Path(path)) for path in fixtures}),
    "config_sha256": receipts.digest(Path("scripts/check_mcp_protocol_phase.sh")),
    "caps": receipts.CAPS, "scenarios": {key: list(value) for key, value in receipts.TASKS_SELECTORS.items()},
    "wheel": record["wheel"], "wheel_sha256": record["wheel_sha256"], "install_root": str(install),
    "verifier_python": os.environ["MCP_PROTOCOL_VERIFIER_PYTHON"],
    "tasks": {
        "gateway_executable": os.environ["TASKS_GATEWAY_EXECUTABLE"],
        "gateway_wheel": os.environ["TASKS_GATEWAY_WHEEL"],
        "before": str(root.parent / "pmcp-before.json"),
        "after_tools": str(root.parent / "pmcp-after-tools.json"),
        "tool_outcomes": str(root.parent / "tool-outcomes.json"),
        "retrospective": str(root.parent / "pmcp-supplement-before.json"),
    },
})
PY
stage=tasks
verification="$PWD/.venv/runner-verification"
mkdir -m 700 "$verification"
uv venv --python "$BASE_PYTHON" "$private/harness" > "$private/harness.log" 2>&1
uv pip install --python "$private/harness/bin/python" 'phase-loop-runtime==0.7.27' >> "$private/harness.log" 2>&1
status=0
timeout --signal=TERM --kill-after=30s 36m "$private/harness/bin/python" - "$verification" <<'PYTHON' > "$private/verification-driver.log" 2>&1 || status=$?
import sys
from pathlib import Path
from phase_loop_runtime.verification_evidence import run_verification, validate_verification_artifact
root = Path(sys.argv[1])
result = run_verification(
    Path.cwd(), root,
    [["git", "ls-files", "--error-unmatch", "pyproject.toml", "uv.lock"], ["git", "diff", "--check"]],
    ["bash", "scripts/check_mcp_protocol_phase.sh", "TASKS"], None, 2100, phase_alias="TASKS",
)
check = validate_verification_artifact(root / "verification.json")
print(f"TASKS runner verification valid={check.ok} code={check.code}")
raise SystemExit(0 if check.ok and result.suite and result.suite.exit_code == 0 else 1)
PYTHON
for log in "$private/verification-driver.log" "$verification/verification.log"; do
    if [[ -f "$log" ]]; then
        sed -nE '/^TASKS [-A-Za-z0-9 ]+(passed|failed|rejected \([a-z_]+\)|valid=[A-Za-z]+ code=[A-Za-z_0-9]+)$/p' "$log"
    fi
done
for artifact in verification.json verification.log; do
    if [[ -f "$verification/$artifact" ]]; then
        cp "$verification/$artifact" "$export_root/"
    fi
done
rm -f "$export_root/status.txt"
printf 'source=%s\nrun=%s\nexit=%s\npeak_bytes=%s\n' "$revision" "$GITHUB_RUN_ID" "$status" "$(cat "$cg/memory.peak")" > "$export_root/status.txt"
for receipt in "$MCP_TASKS_EVIDENCE_ROOT"/*.json; do
    [[ "$(basename "$receipt")" == run.json ]] || cp "$receipt" "$export_root/"
done
cp "$MCP_PROTOCOL_WHEEL" "$export_root/"
(cd "$export_root" && sha256sum -- * > SHA256SUMS)
exit "$status"
