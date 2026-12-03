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
trap 'status=$?; printf "source=%s\nrun=%s\nstage=%s\nexit=%s\npeak_bytes=%s\n" "$revision" "$GITHUB_RUN_ID" "$stage" "$status" "$(cat "$cg/memory.peak")" > "$export_root/status.txt"; (cd "$export_root" && sha256sum -- * > SHA256SUMS); exit "$status"' EXIT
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
stage=replay
status=0
timeout --signal=TERM --kill-after=15s 5m "$MCP_PROTOCOL_VERIFIER_PYTHON" scripts/release_smoke.py \
    --wheel --protocol-only --protocol-phase CLAIMS --wheel-path "$MCP_PROTOCOL_WHEEL" \
    --wheel-sha256 "$MCP_PROTOCOL_WHEEL_SHA256" --install-root "$MCP_PROTOCOL_INSTALL_ROOT" \
    --wire-receipt "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json" > "$private/replay.log" 2>&1 || status=$?
sed -nE '/^CLAIMS (packaged replay passed|failed \([a-z_]+\))$/p' "$private/replay.log" | tee "$export_root/replay-status.txt"
test "$status" = 0 || exit "$status"
cp "$MCP_PROTOCOL_EVIDENCE_ROOT/wire.json" "$export_root/"
stage=controls
"$MCP_PROTOCOL_VERIFIER_PYTHON" - "$private" <<'PY' | tee "$export_root/controls.txt"
import copy
import os
import sys
import tempfile
from pathlib import Path
from scripts import protocol_receipts as receipts

source = Path(os.environ["MCP_PROTOCOL_EVIDENCE_ROOT"]) / "wire.json"
manifest = receipts.load(Path(os.environ["MCP_PROTOCOL_RUN_MANIFEST"]))
original = receipts.load(source)
for mutation, expected in (
    ("undeclared-substitution", "claims_declaration_observation"),
    ("obsolete-substitution", "claims_declaration_observation"),
    ("missing-observation", "claims_declaration_cases"),
    ("wrong-reply-id", "frame_correlation"),
    ("task-result", "claims_declaration_observation"),
):
    wire = copy.deepcopy(original)
    declarations = wire["declarations"]
    declared = declarations[1]
    frames = wire["sessions"]["july_declarations"]["frames"]
    if mutation.endswith("substitution"):
        declared["request"] = declarations[0 if mutation.startswith("undeclared") else 2]["request"]
    elif mutation == "missing-observation":
        declarations.pop(1)
    elif mutation == "wrong-reply-id":
        next(frame for frame in frames if receipts.projection_digest(frame) == declared["frame_sha256"])["received"] += 1
    else:
        declared["response"]["resultType"] = "task"
    declared.pop("observation_id")
    declared["observation_id"] = receipts.projection_digest([receipts.binding(manifest), declared])
    with tempfile.TemporaryDirectory(dir=sys.argv[1], prefix="control-") as directory:
        root = Path(directory)
        mutant = root / "wire.json"
        receipts.publish(mutant, wire)
        try:
            receipts.verify_wire(root, manifest)
        except receipts.ReceiptError as exc:
            if str(exc) != expected:
                raise SystemExit(f"{mutation}: unexpected rejection ({exc})") from None
        else:
            raise SystemExit(f"{mutation}: accepted")
        mutant.unlink()
        with mutant.open("xb") as stream:
            stream.write(source.read_bytes())
        receipts.verify_wire(root, manifest)
        print(f"{mutation}: rejected ({expected}), byte-identical restoration passed")
PY
stage=complete
