#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH="$(dirname "$BASE_PYTHON"):$HOME/.local/bin:/usr/bin:/bin"
export UV_CONCURRENT_BUILDS=2 UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_INSTALLS=2
export CARGO_BUILD_JOBS=2 MAKEFLAGS=-j2
export OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2 RAYON_NUM_THREADS=2
export MCP_MAX_PLUGIN_WORKERS=2 MCP_MAX_MEMORY_MB=512 PYTHON_DOTENV_DISABLED=1
export MCP_SKIP_PLUGIN_PREINDEX=true
private="$RUNNER_TEMP/claims-private"
export_root="$RUNNER_TEMP/claims-export"
mkdir -m 700 "$private" "$export_root"
stage=admission
exec 3>&2
trap 'printf "CLAIMS candidate %s failed (line %s)\n" "$stage" "$LINENO" >&3' ERR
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
git -C "$GITHUB_WORKSPACE" worktree add --detach "$private/verifier" "$revision" > "$private/checkout.log" 2>&1
cd "$private/verifier"
trap 'status=$?; printf "source=%s\nrun=%s\nstage=%s\nexit=%s\npeak_bytes=%s\n" "$revision" "$GITHUB_RUN_ID" "$stage" "$status" "$(cat "$cg/memory.peak")" > "$export_root/status.txt"; (cd "$export_root" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS); exit "$status"' EXIT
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
    --install-root "$MCP_PROTOCOL_INSTALL_ROOT" \
    --wheel-path "$RUNNER_TEMP/retained/index_it_mcp-1.6.0-py3-none-any.whl" \
    --wheel-sha256 703da138a75f3208bbc275721529b66d441aad6636ba96ee382aa53891e2440c > "$private/provision.log" 2>&1
export MCP_PROTOCOL_WHEEL="$(find "$MCP_PROTOCOL_INSTALL_ROOT/wheel" -name '*.whl' -type f -print)"
export MCP_PROTOCOL_WHEEL_SHA256="$(sha256sum "$MCP_PROTOCOL_WHEEL" | cut -d' ' -f1)"
cp "$MCP_PROTOCOL_WHEEL" "$export_root/"
export MCP_PROTOCOL_EVIDENCE_ROOT="$private/replay"
export MCP_PROTOCOL_RUN_MANIFEST="$MCP_PROTOCOL_EVIDENCE_ROOT/run.json"
mkdir -m 700 "$MCP_PROTOCOL_EVIDENCE_ROOT"
stage=manifest
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PY'
import os
import platform
import secrets
from pathlib import Path
from scripts import protocol_receipts as receipts
from scripts.installed_runtime_smoke import COMPARATOR_SOURCE, SOURCE

install = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
record = receipts.load(install / "install.json")
receipts.publish(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]), {
    "schema": "mcp_protocol_run.v1", "phase": "CLAIMS", "nonce": secrets.token_hex(16),
    "owner": os.getuid(), "authority": "disposable_local_fixture",
    "verifier_revision": record["source_revision"], "source_revision": record["source_revision"],
    "candidate_tree": receipts.claims_git("rev-parse", "HEAD^{tree}").decode().strip(),
    "source_checkout": str(Path.cwd()), "platform": [platform.system(), platform.machine()],
    "lock_sha256": record["lock_sha256"],
    "fixture_sha256": receipts.projection_digest([SOURCE, COMPARATOR_SOURCE]),
    "config_sha256": receipts.projection_digest(receipts.CAPS),
    "caps": receipts.CAPS, "scenarios": {"packaged": [*receipts.PACKAGED, *receipts.CLAIMS_DECLARATIONS]},
    "wheel": record["wheel"], "wheel_sha256": record["wheel_sha256"], "install_root": str(install),
    "verifier_python": os.environ["MCP_PROTOCOL_VERIFIER_PYTHON"],
})
PY
stage=final-manifest
export MCP_PROTOCOL_EVIDENCE_ROOT="$private/final"
mkdir -m 700 "$private/manifests" "$MCP_PROTOCOL_EVIDENCE_ROOT"
export MCP_PROTOCOL_RUN_MANIFEST="$private/manifests/final.json"
chmod 600 "$RUNNER_TEMP/before/pmcp-before.json"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTEST_ADDOPTS= PYTEST_PLUGINS=
env -u MCP_PROTOCOL_RUN_MANIFEST "$MCP_PROTOCOL_VERIFIER_PYTHON" - "$MCP_PROTOCOL_RUN_MANIFEST" <<'PY' > "$private/collection.log" 2>&1 || { sed -nE '/^CLAIMS collection claims-[a-z-]+ exit=[0-9]+$/p' "$private/collection.log"; exit 1; }
import os
import platform
import secrets
import sys
from pathlib import Path
import pytest
from scripts import protocol_receipts as receipts

class Inventory:
    def pytest_collection_finish(self, session):
        self.nodes = sorted(item.nodeid for item in session.items)

nodes = {}
for name, selectors in receipts.claims_selectors("final").items():
    inventory = Inventory()
    status = pytest.main([*receipts.PYTEST_OPTIONS, "--collect-only", *selectors], plugins=[inventory])
    if status:
        print(f"CLAIMS collection {name} exit={int(status)}", file=sys.__stderr__)
        raise SystemExit(1)
    nodes[name] = inventory.nodes
temp = Path(os.environ["RUNNER_TEMP"])
replay = temp / "claims-private/replay/run.json"
receipts.publish(Path(sys.argv[1]), {
    "schema": "mcp_claims_run.v1", "phase": "CLAIMS", "mode": "final",
    "nonce": secrets.token_hex(16), "owner": os.getuid(),
    "verifier_revision": receipts.git_revision(Path.cwd()),
    "verifier_python": os.environ["MCP_PROTOCOL_VERIFIER_PYTHON"],
    "lock_sha256": receipts.digest(Path("uv.lock")),
    "platform": [platform.system(), platform.machine()],
    "originals": {"wire": None, "tools": str(temp / "tools"), "measure": None,
                  "tools_before": str(temp / "before/pmcp-before.json"), "measure_note": None},
    "replay": {"manifest": str(replay), "manifest_sha256": receipts.digest(replay)},
    "nodes": nodes,
})
PY
stage=final
verification="$PWD/.venv/runner-verification"
mkdir -m 700 "$verification"
uv venv --python "$BASE_PYTHON" "$private/harness" > "$private/harness.log" 2>&1
uv pip install --python "$private/harness/bin/python" 'phase-loop-runtime==0.7.27' >> "$private/harness.log" 2>&1
status=0
timeout --signal=TERM --kill-after=30s 31m "$private/harness/bin/python" - "$verification" <<'PY' > "$private/verification-driver.log" 2>&1 || status=$?
import sys
from pathlib import Path
from phase_loop_runtime.verification_evidence import run_verification, validate_verification_artifact

root = Path(sys.argv[1])
result = run_verification(
    Path.cwd(), root, [["git", "diff", "--check"]],
    ["bash", "scripts/check_mcp_protocol_phase.sh", "CLAIMS"], None, 1800, phase_alias="CLAIMS",
)
check = validate_verification_artifact(root / "verification.json")
print(f"CLAIMS runner verification valid={check.ok} code={check.code}")
raise SystemExit(1 if not check.ok or not result.suite else result.suite.exit_code)
PY
for log in "$private/verification-driver.log" "$verification/verification.log"; do
    if [[ -f "$log" ]]; then
        sed -nE '/^CLAIMS [-A-Za-z0-9 ]+(passed|failed|rejected \([a-z_]+\)|valid=[A-Za-z]+ code=[A-Za-z_0-9]+)$/p' "$log" | tee -a "$export_root/stages.txt"
    fi
done
if [[ -f "$verification/verification.json" ]]; then
    cp "$verification/verification.json" "$export_root/"
fi
if [[ -f "$verification/verification.log" ]] &&
    ! grep -Eqv '^(suite interpreter: /opt/hostedtoolcache/Python/[0-9.]+/x64/bin/python3|CLAIMS [a-zA-Z0-9 -]+|CLAIMS (failed|receipt rejected) \([a-z_]+\)|verification-artifact-sha256:[0-9a-f]{64}|)$' "$verification/verification.log"; then
    cp "$verification/verification.log" "$export_root/"
fi
stage=export
"$MCP_PROTOCOL_VERIFIER_PYTHON" - "$export_root" <<'PYTHON'
import os
from pathlib import Path
import shutil
import sys
from scripts import protocol_receipts as receipts

export = Path(sys.argv[1])
root = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"])
manifest = Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"])
replay = root.parent / "replay"
install = Path(os.environ["MCP_PROTOCOL_INSTALL_ROOT"])
allowed = {
    "driver.started", "compatibility.json", "replay.status", *receipts.CLAIMS_MATRIX_WITNESSES,
}
for group in receipts.claims_selectors("final"):
    allowed.update((f"pytest-{group}.json", f"completion-{group}.json", f"failure-{group}.json"))
for subdir, inputs in {
    "final": [(root / name, name) for name in sorted(allowed)] + [(manifest, "run.json")],
    "replay": [(replay / name, name) for name in ("run.json", "wire.json")],
    "install": [(install / "install.json", "install.json")],
}.items():
    destination = export / subdir
    destination.mkdir(mode=0o700)
    for path, name in inputs:
        if not path.exists() and not path.is_symlink():
            continue
        receipts.private(path)
        receipts.require(not any(marker in path.read_bytes() for marker in receipts.DIAGNOSTIC_MARKERS),
                         "claims_export_diagnostic")
        shutil.copyfile(path, destination / name)
PYTHON
stage=null-control
"$MCP_PROTOCOL_VERIFIER_PYTHON" - <<'PYNULL' > "$export_root/null-control.log"
import os,sys,subprocess,tempfile,secrets
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from scripts import protocol_receipts as r
t=Path('/home/runner/work/_temp');q=t/'claims-private';root=q/'null-controls';root.mkdir(mode=0o700)
p=q/'null-controls.json';m={**r.load(q/'manifests/final.json'),'nonce':secrets.token_hex(16),'replay':None}
r.publish(p,m)
def cli(cmd,*extra):
 return subprocess.run([sys.executable,'scripts/protocol_receipts.py',cmd,'--phase','CLAIMS','--mode','final','--root',str(root),'--manifest',str(p),*extra],text=True,capture_output=True,check=True)
assert cli('start-claims').stdout.strip()=='docs-only'
assert cli('run-claims-replay').stdout==''
assert r.load(root/'replay.status')['exit_status'] is None
for g in ['claims-docs','claims-controls']:
 s=Path(tempfile.mkdtemp(dir=root,prefix='pytest-scratch.'))
 osenv={**os.environ,'MCP_CLAIMS_SEALED_PMCP_CANCEL':os.environ['MCP_CLAIMS_SEALED_PMCP_CANCEL'],'MCP_CLAIMS_REPORT_MANIFEST':str(p),'MCP_CLAIMS_REPORT_ROOT':str(root),'MCP_CLAIMS_MODE':'final','MCP_PROTOCOL_PHASE':'CLAIMS','MCP_PROTOCOL_PYTEST_INVOCATION':g,'MCP_PROTOCOL_EVIDENCE_ROOT':str(root),'MCP_PROTOCOL_RUN_MANIFEST':str(p),'PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1','PYTEST_ADDOPTS':'','PYTEST_PLUGINS':'',**dict.fromkeys(('TMPDIR','TMP','TEMP','PYTEST_DEBUG_TEMPROOT'),str(s)),'ARTIFACT_LOCAL_CACHE_DIR':str(s/'artifacts'),'XDG_CACHE_HOME':str(s/'cache'),'XDG_STATE_HOME':str(s/'state')}
 ptest=subprocess.run([sys.executable,'-m','pytest',*r.PYTEST_OPTIONS,*r.claims_selectors('final')[g]],env=osenv)
 clean=cli('clean-pytest','--scratch',str(s))
 print(cli('finish-claims-group','--group',g,'--pytest-status',str(ptest.returncode),'--cleanup-status',str(clean.returncode)).stdout.strip())
v=r.reconcile_claims(p,root,'final');r.publish(root/'compatibility.json',v)
node='tests/test_mcp_protocol_receipts.py::test_claims_matrix_wrong_group_and_missing_witness'
print('groups',v['reports'],'witness files',len(set(r.CLAIMS_MATRIX_WITNESSES)&{f.name for f in root.iterdir()}),'installed','integrated_wire' in v,'matrix','integrated_matrix' in v)
assert set(v['reports']) == {'claims-docs'}
assert not (root/'pytest-claims-controls.json').exists()
failure=r.load(root/'failure-claims-controls.json')
assert set(failure['failures']) == {r.projection_digest(node)}
assert failure['failures'][r.projection_digest(node)]['call']['outcome']=='failed'
assert any(g['locator']=='claims-controls' and g['reason']=='required_group_pytest_failed' for g in v['gaps'])
subprocess.run(['git','diff','--exit-code','cb3436b130a93ffa17b5bc546627367582930f21','HEAD','--','mcp_server','baml_sdk','pyproject.toml','uv.lock','tests/smoke/test_mcp_pmcp_consumer.py'],check=True)
print('null replay: docs credited; witness test failed; controls group withheld')
PYNULL
stage=final
exit "$status"
