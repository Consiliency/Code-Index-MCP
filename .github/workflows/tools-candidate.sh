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
trap 'printf "TOOLS candidate %s failed (line %s)\n" "$stage" "$LINENO" >&3' ERR
{
    printf 'owner=%s host=%s job=%s pid=%s\n' "$(id -un)" "$(hostname)" "$GITHUB_RUN_ID" "$$"
    free -h
    cat /proc/loadavg /proc/pressure/memory
    nproc
    cg="/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)"
    cat "$cg/memory.current"
    test "$(cat "$cg/memory.max")" = 4294967296
    test "$(cat "$cg/memory.swap.max")" = 0
    test "$(cat "$cg/cpu.max")" = '200000 100000'
    awk '/MemAvailable:/{exit !($2 >= 6291456)}' /proc/meminfo
    awk '/SwapTotal:/{total=$2}/SwapFree:/{free=$2}END{exit !(total==0 || free>=total/2)}' /proc/meminfo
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
stage=checkout
revision=e08610f0fc13372c7a738510b181b8e1a092d859
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/source" "$revision" > "$private/checkout.log" 2>&1
verifier_revision=3473ac160fbb94cda7df4f8c33efdfad7055515b
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/verifier" "$verifier_revision" >> "$private/checkout.log" 2>&1
export MCP_TOOLS_VERIFIER_REVISION="$verifier_revision"
cd "$private/verifier"
stage=setup
"$BASE_PYTHON" -m pip install uv > "$private/setup.log" 2>&1
uv sync --locked --extra dev --python "$BASE_PYTHON" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_VERIFIER_PYTHON="$PWD/.venv/bin/python"
export TREE_SITTER_LANGUAGE_PACK_CACHE_DIR="$private/grammars"
"$PWD/.venv/bin/mcp-index" grammars prefetch --language python --cache-dir "$TREE_SITTER_LANGUAGE_PACK_CACHE_DIR" >> "$private/setup.log" 2>&1
export MCP_PROTOCOL_INSTALL_ROOT="$private/install"
stage=archived_install
export MCP_TOOLS_SOURCE="$private/source" MCP_TOOLS_BASELINE_REVISION="$revision"
export MCP_TOOLS_BASELINE_SHA256=264c0c23689419d679a971f27075ec2f471a342c5b92322c35e22d4585b7f44b
export MCP_TOOLS_ORIGINAL_WHEEL="$RUNNER_TEMP/tools-retained-candidate/index_it_mcp-1.6.0-py3-none-any.whl"
mkdir -m 700 "$MCP_PROTOCOL_INSTALL_ROOT"
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY' > "$private/provision.log" 2>&1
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
cd "$private/source"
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
    "verifier_revision": os.environ["MCP_TOOLS_VERIFIER_REVISION"],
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
cd "$private/verifier"
timeout --signal=TERM --kill-after=30s 8m bash scripts/check_mcp_protocol_phase.sh WIRE > "$private/wire.log" 2>&1
stage=export
mkdir -m 700 "$RUNNER_TEMP/tools-export"
cp "$MCP_PROTOCOL_WHEEL" "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl wire.json > SHA256SUMS)
printf '%s\n' 'TOOLS exact-candidate WIRE passed'

stage=pmcp_install
pmcp_wheel="$private/pmcp-3.0.3-py3-none-any.whl"
export MCP_TOOLS_PMCP_WHEEL_SHA256=e02ddaf3ad34b97f19cb3c7faa6c337129aa4f03d74815911a9aa01d4d325925
curl --fail --silent --show-error --location --max-time 45 https://files.pythonhosted.org/packages/05/fd/59b0a6d34162d4450d9548b012b9ec762b076d815273cfe6443f4b72547c/pmcp-3.0.3-py3-none-any.whl -o "$pmcp_wheel" > "$private/pmcp-setup.log" 2>&1
test "$(sha256sum "$pmcp_wheel" | cut -d' ' -f1)" = "$MCP_TOOLS_PMCP_WHEEL_SHA256"
uv venv --python "$BASE_PYTHON" "$private/pmcp" >> "$private/pmcp-setup.log" 2>&1
uv pip install --python "$private/pmcp/bin/python" "$pmcp_wheel" -r "$RUNNER_TEMP/tools-retained/pmcp-dependencies.txt" >> "$private/pmcp-setup.log" 2>&1
uv pip freeze --python "$private/pmcp/bin/python" | sed '/^pmcp[ =@]/d' > "$RUNNER_TEMP/tools-export/pmcp-dependencies.txt"
export MCP_TOOLS_PMCP="$private/pmcp/bin/pmcp"
export MCP_TOOLS_EVIDENCE_ROOT="$private/tools"
export MCP_TOOLS_RUN_MANIFEST="$MCP_TOOLS_EVIDENCE_ROOT/run.json"
export MCP_TOOLS_GATEWAY_WHEEL="$pmcp_wheel"
mkdir -m 700 "$MCP_TOOLS_EVIDENCE_ROOT"
cp "$RUNNER_TEMP/tools-retained/pmcp-before.json" "$private/pmcp-before.json"
chmod 600 "$private/pmcp-before.json"
stage=tools_manifest
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY'
import os
from pathlib import Path
from scripts import protocol_receipts as checker
root = Path(os.environ["MCP_TOOLS_EVIDENCE_ROOT"])
before = root.parent / "pmcp-before.json"
checker.publish(Path(os.environ["MCP_TOOLS_RUN_MANIFEST"]), {
    "schema": "mcp_protocol_tools_run.v1",
    "candidate_wire_manifest": os.environ["MCP_PROTOCOL_RUN_MANIFEST"],
    "candidate_wire_sha256": checker.digest(Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"]) / "wire.json"),
    "before_receipt": str(before),
    "before_sha256": "f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106",
    "before_identity": {
        "source_revision": "0dfae0583a2b68ae60896bc88f183e698fb3b127",
        "lock_sha256": "c4c444a71fa02a589009a209d3875aa47642a2b2dd32de66447bb0d643d56bdd",
        "wheel_sha256": "f1a19bb41f48c020a26d87bfdbb0d4b890aa1520c081a4ced1592582ca0a5fbb",
        "gateway_entrypoint_sha256": "a2c497058bb9b3067c9651039a0d94878416861aa46faa8c023da9671677e0ed",
        "gateway_wheel_sha256": os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"],
        "config_sha256": checker.pmcp_configuration_digest(),
    },
    "gateway_executable": os.environ["MCP_TOOLS_PMCP"],
    "gateway_wheel": os.environ["MCP_TOOLS_GATEWAY_WHEEL"],
    "gateway_wheel_sha256": os.environ["MCP_TOOLS_PMCP_WHEEL_SHA256"],
})
PY
stage=integrated_retrospective_candidate
(
    unset MCP_PROTOCOL_RUN_MANIFEST MCP_TOOLS_RUN_MANIFEST
    export MCP_TOOLS_PMCP_SUPPLEMENT=1 MCP_PROTOCOL_CHECKPOINT=after-tools
    export MCP_TOOLS_COLLECTOR_REVISION="$verifier_revision"
    export MCP_TOOLS_ORIGINAL_BEFORE_SHA256=f89cdd38f446f33938108596a688298e4ecc6f388635a370ec42176c12bb4106
    export MCP_TOOLS_PMCP_DEPENDENCIES_SHA256=79e122f5678256e9c2ae9e97c6a3f3be6381bdd61d4138a264b12c24e472dcf0
    export MCP_PROTOCOL_EVIDENCE_ROOT="$private/supplement"
    mkdir -m 700 "$MCP_PROTOCOL_EVIDENCE_ROOT"
    timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" \
        -m pytest -o addopts= -o log_cli=false --no-cov --tb=short --show-capture=no \
        -p no:xdist -p no:cacheprovider -q \
        tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_task_lifecycle_checkpoint > "$private/supplement.log" 2>&1 || {
            sed -nE 's|^(tests/[^: ]+\.py:[0-9]+):.*|\1|p' "$private/supplement.log" | sort -u
            exit 1
        }
)
stage=supplement_read_only_verification
cp "$RUNNER_TEMP/tools-retrospective/pmcp-supplement-before.json" "$private/supplement/"
chmod 600 "$private/supplement/pmcp-supplement-before.json"
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PYTHON'
import os
from pathlib import Path
from scripts import protocol_receipts as r
tools = Path(os.environ["MCP_TOOLS_EVIDENCE_ROOT"])
root = tools.parent / "supplement"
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
        root / "pmcp-supplement-before.json", root / "pmcp-supplement-after-tools.json",
        expected, collector_revision=r.git_revision(Path.cwd()),
    )
except r.ReceiptError as exc:
    raise SystemExit(f"PMCP supplement rejected ({exc})") from None
r.publish(Path(os.environ["RUNNER_TEMP"]) / "tools-export" / "pmcp-supplement-comparison.json", comparison)
PYTHON
for receipt in pmcp-supplement-before.json pmcp-supplement-after-tools.json; do
    install -m 600 "$private/supplement/$receipt" "$MCP_TOOLS_EVIDENCE_ROOT/"
    install -m 600 "$private/supplement/$receipt" "$RUNNER_TEMP/tools-export/"
done
install -m 600 "$RUNNER_TEMP/tools-export/pmcp-supplement-comparison.json" "$MCP_TOOLS_EVIDENCE_ROOT/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
printf '%s\n' 'TOOLS exact-wheel PMCP supplement comparison passed'
stage=tools_full
verification="$PWD/.venv/runner-verification"
mkdir -m 700 "$verification"
uv venv --python "$BASE_PYTHON" "$private/harness" > "$private/harness.log" 2>&1
uv pip install --python "$private/harness/bin/python" 'phase-loop-runtime==0.7.27' >> "$private/harness.log" 2>&1
set +e
timeout --signal=TERM --kill-after=30s 16m "$private/harness/bin/python" - "$verification" <<'PYTHON' > "$private/tools.log" 2>&1
import sys
from pathlib import Path
from phase_loop_runtime.verification_evidence import run_verification, validate_verification_artifact
root = Path(sys.argv[1])
result = run_verification(
    Path.cwd(), root,
    [["git", "ls-files", "--error-unmatch", "pyproject.toml", "uv.lock"], ["git", "diff", "--check"]],
    ["bash", "scripts/check_mcp_protocol_phase.sh", "TOOLS"], None, 900, phase_alias="TOOLS",
)
check = validate_verification_artifact(root / "verification.json")
print(f"TOOLS runner verification valid={check.ok} code={check.code}")
raise SystemExit(0 if check.ok and result.suite and result.suite.exit_code == 0 else 1)
PYTHON
status=$?
set -e
for log in "$private/tools.log" "$verification/verification.log"; do
    if [[ -f "$log" ]]; then
        sed -nE '/^TOOLS (pytest failed|preflight passed|project passed|verify-full passed|receipt rejected \([a-z_]+\)|runner verification valid=[A-Za-z]+ code=[A-Za-z_0-9]+)$/p' "$log"
    fi
done
for artifact in verification.json verification.log; do
    if [[ -f "$verification/$artifact" ]]; then
        cp "$verification/$artifact" "$RUNNER_TEMP/tools-export/"
    fi
done
for receipt in "$MCP_TOOLS_EVIDENCE_ROOT"/*.json; do
    if [[ $receipt != "$MCP_TOOLS_RUN_MANIFEST" ]]; then
        cp "$receipt" "$RUNNER_TEMP/tools-export/"
    fi
done
printf '{"cpu_quota":2,"memory_limit_bytes":4294967296,"peak_cgroup_bytes":%s,"run_id":%s,"full_gate_exit":%s}\n' \
    "$(cat "$cg/memory.peak")" "$GITHUB_RUN_ID" "$status" > "$RUNNER_TEMP/tools-export/caps.json"
(
    cd "$RUNNER_TEMP/tools-export"
    shopt -s nullglob
    sha256sum -- *.whl *.json *.log pmcp-dependencies.txt > SHA256SUMS
)
test "$status" = 0
