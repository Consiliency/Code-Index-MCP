#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH="$(dirname "$BASE_PYTHON"):$HOME/.local/bin:/usr/bin:/bin"
export UV_CONCURRENT_BUILDS=2 UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=2
export CARGO_BUILD_JOBS=2 MAKEFLAGS=-j2
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512 PYTHON_DOTENV_DISABLED=1
export MCP_SKIP_PLUGIN_PREINDEX=true
private="$RUNNER_TEMP/tools-private"
mkdir -m 700 "$private"
stage=admission
exec 3>&2
trap 'printf "TOOLS baseline %s failed\n" "$stage" >&3' ERR
{
    printf 'owner=%s host=%s job=%s pid=%s\n' "$(id -un)" "$(hostname)" "$GITHUB_RUN_ID" "$$"
    free -h
    cat /proc/loadavg /proc/pressure/memory
    nproc
    cg="/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)"
    cat "$cg/memory.current"
    stage=admission_memory_cap
    test "$(cat "$cg/memory.max")" = 4294967296
    stage=admission_swap_cap
    test "$(cat "$cg/memory.swap.max")" = 0
    stage=admission_cpu_cap
    test "$(cat "$cg/cpu.max")" = '200000 100000'
    stage=admission_available_memory
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
    stage=admission_swap_headroom
    awk '/SwapTotal:/{total=$2}/SwapFree:/{free=$2}END{exit !(total==0 || free>=total/2)}' /proc/meminfo
    stage=admission_load
    awk -v cores="$(nproc)" '{exit !($1 <= cores)}' /proc/loadavg
} > "$private/admission.log" 2>&1
stage=checkout
revision=0dfae0583a2b68ae60896bc88f183e698fb3b127
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/source" "$revision" > "$private/checkout.log" 2>&1
cd "$private/source"
stage=setup
"$BASE_PYTHON" -m pip install uv > "$private/setup.log" 2>&1
uv sync --locked --extra dev --python "$BASE_PYTHON" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_VERIFIER_PYTHON="$PWD/.venv/bin/python"
export TREE_SITTER_LANGUAGE_PACK_CACHE_DIR="$private/grammars"
"$PWD/.venv/bin/mcp-index" grammars prefetch --language python --cache-dir "$TREE_SITTER_LANGUAGE_PACK_CACHE_DIR" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_INSTALL_ROOT="$private/install"
stage=retained_install
retained="$RUNNER_TEMP/tools-retained"
export MCP_TOOLS_BASELINE_REVISION="$revision"
export MCP_TOOLS_BASELINE_SHA256=f1a19bb41f48c020a26d87bfdbb0d4b890aa1520c081a4ced1592582ca0a5fbb
test "$(sha256sum "$retained/wire.json" | cut -d' ' -f1)" = a4314dccfc704db3272110f5619e1d1123e319f619069aca301e0c9b3181e253
mkdir -m 700 "$MCP_PROTOCOL_INSTALL_ROOT"
export MCP_TOOLS_ORIGINAL_WHEEL="$retained/index_it_mcp-1.6.0-py3-none-any.whl"
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY' > "$private/provision.log" 2>&1
import os
from pathlib import Path
import venv
from scripts.release_smoke import _run, _stage_wheel, _venv_bin
from scripts.protocol_receipts import digest, publish, verify_install_files
root = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
source = Path.cwd()
revision = os.environ["MCP_TOOLS_BASELINE_REVISION"]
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
    "source_revision": revision, "lock_sha256": digest(source / "uv.lock"),
    "wheel_sha256": wheel_sha256, "wheel": str(wheel), "entrypoint": str(entrypoint),
    "entrypoint_sha256": digest(entrypoint), "constraints_sha256": digest(constraints),
    "python": str(python),
}
record["dependencies"] = verify_install_files(root, record)
publish(root / "install.json", record)
PY
export MCP_PROTOCOL_EVIDENCE_ROOT="$private/wire"
export MCP_PROTOCOL_RUN_MANIFEST="$MCP_PROTOCOL_EVIDENCE_ROOT/run.json"
export MCP_PROTOCOL_WHEEL="$(find "$MCP_PROTOCOL_INSTALL_ROOT/wheel" -name '*.whl' -type f -print)"
export MCP_PROTOCOL_WHEEL_SHA256="$(sha256sum "$MCP_PROTOCOL_WHEEL" | cut -d' ' -f1)"
mkdir -m 700 "$MCP_PROTOCOL_EVIDENCE_ROOT"
stage=wire_manifest
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY'
import os, platform, secrets
from pathlib import Path
from scripts import protocol_receipts as wire
from scripts.installed_runtime_smoke import SOURCE, COMPARATOR_SOURCE, _json_digest
source = Path.cwd()
record = wire.load(Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"]) / "install.json")
wire.publish(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]), {
    "schema": "mcp_protocol_run.v1",
    "phase": "WIRE",
    "nonce": secrets.token_hex(16),
    "owner": os.getuid(),
    "authority": "disposable_local_fixture",
    "verifier_revision": record["source_revision"],
    "source_revision": record["source_revision"],
    "source_checkout": str(source),
    "platform": [platform.system(), platform.machine()],
    "lock_sha256": record["lock_sha256"],
    "fixture_sha256": _json_digest([SOURCE, COMPARATOR_SOURCE]),
    "config_sha256": _json_digest(wire.CAPS),
    "caps": wire.CAPS,
    "scenarios": {kind: list(ids) for kind, ids in wire.SCENARIOS.items()},
    "wheel": record["wheel"],
    "wheel_sha256": record["wheel_sha256"],
    "install_root": os.environ["MCP_PROTOCOL_INSTALL_ROOT"],
    "verifier_python": os.environ["MCP_PROTOCOL_VERIFIER_PYTHON"],
})
PY
stage=wire
timeout --signal=TERM --kill-after=30s 8m bash scripts/check_mcp_protocol_phase.sh WIRE > "$private/wire.log" 2>&1
stage=export
mkdir -m 700 "$RUNNER_TEMP/tools-export"
cp "$MCP_PROTOCOL_WHEEL" "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl wire.json > SHA256SUMS)
printf '%s\n' 'TOOLS exact-baseline WIRE passed'

stage=pmcp_install
pmcp_wheel="$private/pmcp-3.0.3-py3-none-any.whl"
export MCP_TOOLS_PMCP_WHEEL_SHA256=e02ddaf3ad34b97f19cb3c7faa6c337129aa4f03d74815911a9aa01d4d325925
curl --fail --silent --show-error --location --max-time 45 https://files.pythonhosted.org/packages/05/fd/59b0a6d34162d4450d9548b012b9ec762b076d815273cfe6443f4b72547c/pmcp-3.0.3-py3-none-any.whl -o "$pmcp_wheel" > "$private/pmcp-setup.log" 2>&1
test "$(sha256sum "$pmcp_wheel" | cut -d' ' -f1)" = "$MCP_TOOLS_PMCP_WHEEL_SHA256"
uv venv --python "$BASE_PYTHON" "$private/pmcp" >> "$private/pmcp-setup.log" 2>&1
uv pip install --python "$private/pmcp/bin/python" "$pmcp_wheel" 'mcp==2.3.0' 'mcp-types==2.3.0' >> "$private/pmcp-setup.log" 2>&1
uv pip freeze --python "$private/pmcp/bin/python" | sed '/^pmcp[ =@]/d' > "$RUNNER_TEMP/tools-export/pmcp-dependencies.txt"
export MCP_TOOLS_PMCP="$private/pmcp/bin/pmcp"
export MCP_PROTOCOL_PHASE=TOOLS MCP_PROTOCOL_CHECKPOINT=before
export MCP_PROTOCOL_EVIDENCE_ROOT="$private/pmcp-before"
unset MCP_PROTOCOL_RUN_MANIFEST
mkdir -m 700 "$MCP_PROTOCOL_EVIDENCE_ROOT"
stage=pmcp_before
cd "$GITHUB_WORKSPACE"
timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p no:cacheprovider -q tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_checkpoint > "$private/pmcp.log" 2>&1
stage=pmcp_receipt
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY'
import importlib.util
import os
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location(
    "tools_receipts", Path(".github/workflows/tools-receipts.py")
)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)
root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
checker.publish(root / "expected.json", {
    "source_revision": os.environ["MCP_TOOLS_BASELINE_REVISION"],
    "wheel_sha256": os.environ["MCP_TOOLS_BASELINE_SHA256"],
    "lock_sha256": "c4c444a71fa02a589009a209d3875aa47642a2b2dd32de66447bb0d643d56bdd",
    "gateway_wheel_sha256": os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"],
    "gateway_entrypoint_sha256": checker.digest(Path(os.environ["MCP_TOOLS_PMCP"])),
    "config_sha256": checker.pmcp_configuration_digest(),
})
checker.verify_pmcp_checkpoint(root / "pmcp-before.json", checker.load(root / "expected.json"), "before")
PY
cp "$MCP_PROTOCOL_EVIDENCE_ROOT/pmcp-before.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
printf '%s\n' 'TOOLS PMCP before observed'

stage=pmcp_tasks_before
export MCP_TOOLS_TASK_CHECKPOINT=1
timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p no:cacheprovider -q tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_task_lifecycle_checkpoint > "$private/pmcp-tasks.log" 2>&1
cp "$MCP_PROTOCOL_EVIDENCE_ROOT/pmcp-tasks-before.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
printf '%s\n' 'TOOLS PMCP task baseline observed'
