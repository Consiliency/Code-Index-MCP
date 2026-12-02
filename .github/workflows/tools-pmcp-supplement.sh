#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH="$(dirname "$BASE_PYTHON"):$HOME/.local/bin:/usr/bin:/bin"
export UV_CONCURRENT_BUILDS=2 UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=2
export CARGO_BUILD_JOBS=2 MAKEFLAGS=-j2
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512 PYTHON_DOTENV_DISABLED=1
export MCP_SKIP_PLUGIN_PREINDEX=true
export MCP_TOOLS_PMCP_SUPPLEMENT=1

private="$RUNNER_TEMP/tools-supplement-private"
export_dir="$RUNNER_TEMP/tools-supplement-export"
exec 3>&2
stage=workspace
trap 'printf "TOOLS PMCP supplement failed at %s\n" "$stage" >&3' ERR
mkdir -m 700 "$private" "$export_dir"

cg="/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)"
{
    stage=admission_observation
    printf 'owner=%s host=%s job=%s pid=%s\n' "$(id -un)" "$(hostname)" "$GITHUB_RUN_ID" "$$"
    free -h
    cat /proc/loadavg /proc/pressure/memory
    nproc
    cat "$cg/memory.current"
    stage=admission_memory_cap
    test "$(cat "$cg/memory.max")" = 4294967296
    stage=admission_swap_cap
    test "$(cat "$cg/memory.swap.max")" = 0
    stage=admission_cpu_cap
    test "$(cat "$cg/cpu.max")" = '200000 100000'
    stage=admission_host_memory
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
    stage=admission_host_swap
    awk '/SwapTotal:/{total=$2}/SwapFree:/{free=$2}END{exit !(total==0 || free>=total/2)}' /proc/meminfo
    stage=admission_host_load
    capacity_deadline=$((SECONDS + 90))
    until awk -v cores="$(nproc)" '{exit !($1 <= cores)}' /proc/loadavg; do
        if (( SECONDS >= capacity_deadline )); then
            printf 'TOOLS hosted runner exceeded its load threshold for 90 seconds\n' >&3
            exit 1
        fi
        sleep 10
    done
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
    awk '/SwapTotal:/{total=$2}/SwapFree:/{free=$2}END{exit !(total==0 || free>=total/2)}' /proc/meminfo
    awk -v cores="$(nproc)" '{exit !($1 <= cores)}' /proc/loadavg
} > "$private/admission.log" 2>&1

stage=verifier
export MCP_TOOLS_COLLECTOR_REVISION=89c21290951ab2aef87f647b0e4d8f272907170e
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/verifier" "$MCP_TOOLS_COLLECTOR_REVISION" > "$private/checkout.log" 2>&1
cd "$private/verifier"
"$BASE_PYTHON" -m pip install uv > "$private/setup.log" 2>&1
uv sync --locked --extra dev --python "$BASE_PYTHON" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_VERIFIER_PYTHON="$PWD/.venv/bin/python"
export TREE_SITTER_LANGUAGE_PACK_CACHE_DIR="$private/grammars"
"$PWD/.venv/bin/mcp-index" grammars prefetch --language python --cache-dir "$TREE_SITTER_LANGUAGE_PACK_CACHE_DIR" >> "$private/setup.log" 2>&1
test "$(git rev-parse HEAD)" = "$MCP_TOOLS_COLLECTOR_REVISION"
export MCP_TOOLS_ORIGINAL_BEFORE_SHA256=f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106
export MCP_TOOLS_PMCP_WHEEL_SHA256=e02ddaf3ad34b97f19cb3c7faa6c337129aa4f03d74815911a9aa01d4d325925
export MCP_TOOLS_PMCP_DEPENDENCIES_SHA256=79e122f5678256e9c2ae9e97c6a3f3be6381bdd61d4138a264b12c24e472dcf0
baseline="$RUNNER_TEMP/tools-retained"
candidate="$RUNNER_TEMP/tools-retained-candidate"
test "$(sha256sum "$baseline/pmcp-before.json" | cut -d' ' -f1)" = "$MCP_TOOLS_ORIGINAL_BEFORE_SHA256"
test "$(sha256sum "$baseline/pmcp-dependencies.txt" | cut -d' ' -f1)" = "$MCP_TOOLS_PMCP_DEPENDENCIES_SHA256"

stage=pmcp_install
export MCP_TOOLS_GATEWAY_WHEEL="$private/pmcp-3.0.3-py3-none-any.whl"
curl --fail --silent --show-error --location --max-time 45 \
    https://files.pythonhosted.org/packages/05/fd/59b0a6d34162d4450d9548b012b9ec762b076d815273cfe6443f4b72547c/pmcp-3.0.3-py3-none-any.whl \
    -o "$MCP_TOOLS_GATEWAY_WHEEL" > "$private/pmcp-setup.log" 2>&1
test "$(sha256sum "$MCP_TOOLS_GATEWAY_WHEEL" | cut -d' ' -f1)" = "$MCP_TOOLS_PMCP_WHEEL_SHA256"
uv venv --python "$BASE_PYTHON" "$private/pmcp" >> "$private/pmcp-setup.log" 2>&1
uv pip install --python "$private/pmcp/bin/python" "$MCP_TOOLS_GATEWAY_WHEEL" \
    -r "$baseline/pmcp-dependencies.txt" >> "$private/pmcp-setup.log" 2>&1
uv pip check --python "$private/pmcp/bin/python" >> "$private/pmcp-setup.log" 2>&1
export MCP_TOOLS_PMCP="$private/pmcp/bin/pmcp"

collect() {
    export MCP_PROTOCOL_CHECKPOINT="$1"
    export MCP_TOOLS_BASELINE_REVISION="$2"
    export MCP_TOOLS_BASELINE_SHA256="$3"
    export MCP_TOOLS_ORIGINAL_WHEEL="$4/index_it_mcp-1.6.0-py3-none-any.whl"
    export MCP_PROTOCOL_INSTALL_ROOT="$private/install-$1"
    export MCP_PROTOCOL_EVIDENCE_ROOT="$private/evidence-$1"
    export MCP_TOOLS_SOURCE="$private/source-$1"
    mkdir -m 700 "$MCP_PROTOCOL_INSTALL_ROOT" "$MCP_PROTOCOL_EVIDENCE_ROOT"
    stage="install_$1"
    git worktree add --detach "$MCP_TOOLS_SOURCE" "$2" > "$private/install-$1.log" 2>&1
    "$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY' >> "$private/install-$1.log" 2>&1
import os
from pathlib import Path
import venv
from scripts.release_smoke import _run, _stage_wheel, _venv_bin
from scripts.protocol_receipts import digest, publish, verify_install_files

root = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
source = Path(os.environ["MCP_TOOLS_SOURCE"])
wheel_sha256 = os.environ["MCP_TOOLS_BASELINE_SHA256"]
wheel = _stage_wheel(root / "wheel", Path(os.environ["MCP_TOOLS_ORIGINAL_WHEEL"]),
                     wheel_sha256, source=source)
wheel.chmod(0o600)
constraints = root / "constraints.txt"
_run(["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-hashes",
      "--output-file", str(constraints)], cwd=source)
venv.EnvBuilder(with_pip=False).create(root / "venv")
python = _venv_bin(root / "venv", "python")
_run(["uv", "pip", "install", "--python", str(python), "-c", str(constraints),
      str(wheel)], cwd=root, timeout=600)
_run(["uv", "pip", "check", "--python", str(python)], cwd=root)
entrypoint = _venv_bin(root / "venv", "index-it-mcp")
record = {
    "source_revision": os.environ["MCP_TOOLS_BASELINE_REVISION"],
    "lock_sha256": digest(source / "uv.lock"),
    "wheel_sha256": wheel_sha256, "wheel": str(wheel), "entrypoint": str(entrypoint),
    "entrypoint_sha256": digest(entrypoint), "constraints_sha256": digest(constraints),
    "python": str(python),
}
record["dependencies"] = verify_install_files(root, record)
publish(root / "install.json", record)
PY
    stage="observe_$1"
    local log="$private/observe-$1.log"
    if ! timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" \
        -m pytest -o addopts= -o log_cli=false --no-cov --tb=short --show-capture=no \
        -p no:xdist -p no:cacheprovider -q \
        tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_task_lifecycle_checkpoint > "$log" 2>&1; then
        sed -nE 's/^(tests\/smoke\/test_mcp_pmcp_consumer\.py:[0-9]+):.*/\1/p' "$log" >&2
        local diag="$MCP_PROTOCOL_EVIDENCE_ROOT/pmcp-admission-diagnostic.json"
        if test -f "$diag"; then
            cp "$diag" "$export_dir/pmcp-admission-diagnostic-$1.json"
        fi
        return 1
    fi
    cp "$MCP_PROTOCOL_EVIDENCE_ROOT/pmcp-supplement-$1.json" "$export_dir/"
}

stage=selected_identity
test "$(sha256sum "$candidate/tool-outcomes.json" | cut -d' ' -f1)" = 953dd9103f3f59181f28c4af8aacfbc4f766909eae94d7fff78a25e236a59899
collect after-tools "$MCP_TOOLS_COLLECTOR_REVISION" \
    2f152959818d481c1732f3aca5715f2378cbf3f4ea46db795577b18e5a326150 "$candidate"
stage=compare_exact_candidate
cp "$RUNNER_TEMP/tools-retrospective/pmcp-supplement-before.json" "$private/pmcp-supplement-before.json"
chmod 600 "$private/pmcp-supplement-before.json"
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PYCOMPARE'
import os
from pathlib import Path
from scripts import protocol_receipts as r

root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
install = r.load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
launcher = Path(os.environ["MCP_TOOLS_PMCP"])
gateway_wheel = Path(os.environ["MCP_TOOLS_GATEWAY_WHEEL"])
expected = {key: install[key] for key in ("source_revision", "lock_sha256", "wheel_sha256")}
expected.update({
    "gateway_wheel_sha256": r.digest(gateway_wheel),
    "gateway_entrypoint_sha256": r.digest(launcher),
    "gateway_dependencies_sha256": r.pmcp_dependency_digest(launcher, gateway_wheel),
})
try:
    comparison = r.verify_pmcp_supplement_pair(
        root.parent / "pmcp-supplement-before.json", root / "pmcp-supplement-after-tools.json",
        expected, collector_revision=r.git_revision(Path.cwd()),
    )
except r.ReceiptError as exc:
    raise SystemExit(f"PMCP supplement rejected ({exc})") from None
r.publish(Path(os.environ["RUNNER_TEMP"]) / "tools-supplement-export" /
          "pmcp-supplement-comparison.json", comparison)
PYCOMPARE
stage=publish
printf '{"cpu_quota":2,"memory_limit_bytes":4294967296,"swap_limit_bytes":0,"peak_cgroup_bytes":%s,"run_id":%s}\n' \
    "$(cat "$cg/memory.peak")" "$GITHUB_RUN_ID" > "$export_dir/caps.json"
(cd "$export_dir" && sha256sum -- *.json > SHA256SUMS)
printf '%s\n' 'PMCP exact-wheel supplement verified'
