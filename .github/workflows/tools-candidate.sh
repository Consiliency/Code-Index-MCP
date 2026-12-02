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
trap 'printf "TOOLS candidate %s failed\n" "$stage" >&2' ERR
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
    awk -v cores="$(nproc)" '{exit !($1 <= cores)}' /proc/loadavg
} > "$private/admission.log" 2>&1
stage=checkout
revision=55b5a7f39fb885203fb7fe92f460eb04a6f3845a
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/source" "$revision" > "$private/checkout.log" 2>&1
verifier_revision=a9f499ffb232591ca8847b5c4d7b714714c6acf3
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
stage=retained_install
cd "$private/source"
retained="$RUNNER_TEMP/tools-retained-candidate"
export MCP_TOOLS_BASELINE_REVISION="$revision"
export MCP_TOOLS_BASELINE_SHA256=03ede034891292b8ed327e8c41cfe1d5079ab262ff8e59f6bec9e09512b87bb3
test "$(sha256sum "$retained/wire.json" | cut -d' ' -f1)" = ac20a20864f316831c81ba1eda12475c1b21829cc5bf10e25ddceeb886662ae0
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
stage=tools_suite
set +e
timeout --signal=TERM --kill-after=30s 15m bash scripts/check_mcp_protocol_phase.sh TOOLS > "$private/tools.log" 2>&1
status=$?
set -e
grep -E '^TOOLS (pytest failed|preflight passed|verify passed|receipt rejected \([a-z_]+\))$' "$private/tools.log" || true
for receipt in pmcp-after-tools.json tools-pytest.json tools-installed-{2024-11-05,2025-03-26,2025-11-25,2026-07-28}.json; do
    if test -f "$MCP_TOOLS_EVIDENCE_ROOT/$receipt"; then
        cp "$MCP_TOOLS_EVIDENCE_ROOT/$receipt" "$RUNNER_TEMP/tools-export/"
    fi
done
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
test "$status" = 0

stage=semantic_image
qdrant_image=qdrant/qdrant:v1.17.0@sha256:f1c7272cdac52b38c1a0e89313922d940ba50afd90d593a1605dbbc214e66ffb
docker pull "$qdrant_image" > "$private/semantic-image.log" 2>&1
docker_id=$(docker create "$qdrant_image")
if ! docker cp "$docker_id:/qdrant/qdrant" "$private/qdrant" >> "$private/semantic-image.log" 2>&1; then
    docker rm "$docker_id" >> "$private/semantic-image.log" 2>&1
    exit 1
fi
docker rm "$docker_id" >> "$private/semantic-image.log" 2>&1
stage=semantic_canary
export MCP_TOOLS_QDRANT_BIN="$private/qdrant"
export MCP_TOOLS_QUALIFICATION_ROOT="$private"
export TMPDIR="$private"
timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" "$GITHUB_WORKSPACE/.github/workflows/tools-semantic.py" > "$private/semantic.log" 2>&1
cp "$private/semantic-canary.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
printf '%s\n' 'TOOLS configured semantic canary passed'
stage=pmcp_task_lifecycle
export MCP_TOOLS_TASK_CHECKPOINT=1 MCP_PROTOCOL_CHECKPOINT=after-tools
export MCP_PROTOCOL_EVIDENCE_ROOT="$MCP_TOOLS_EVIDENCE_ROOT"
unset MCP_PROTOCOL_RUN_MANIFEST MCP_TOOLS_RUN_MANIFEST
timeout --signal=TERM --kill-after=30s 8m "$MCP_PROTOCOL_VERIFIER_PYTHON" -m pytest -o addopts= -o log_cli=false --no-cov --tb=no --show-capture=no -p no:xdist -p no:cacheprovider -q tests/smoke/test_mcp_pmcp_consumer.py::test_pmcp_task_lifecycle_checkpoint > "$private/pmcp-tasks.log" 2>&1
cp "$MCP_TOOLS_EVIDENCE_ROOT/pmcp-tasks-after-tools.json" "$RUNNER_TEMP/tools-export/"
(cd "$RUNNER_TEMP/tools-export" && sha256sum -- *.whl *.json pmcp-dependencies.txt > SHA256SUMS)
printf '%s\n' 'TOOLS PMCP task candidate observed'
