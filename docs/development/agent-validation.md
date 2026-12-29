# Agent Validation Contract

Audit date: 2026-07-06 UTC

## Command Matrix

| Command | Purpose | Notes |
| --- | --- | --- |
| `make agent-doctor` | Report local validation and offload readiness. | Metadata only; never prints secret values. |
| `make agent-fast` | Cheap validation gate, offline once the uv cache is filled. | Runs dependency sync, static checks, and focused docs/package truth. |
| `make agent-gate` | pre-PR gate. | Matches the substantive suite protected CI consumes. Also checks formatting, import order and flake8 in `mcp_server`, `tests` and three helper scripts, and new mypy findings in `mcp_server`; `make agent-lint-local` runs only that part. Needs the BAML 0.28.0 toolchain: `BAML_TOOLCHAIN`, or `baml` on `PATH`. |
| `make agent-full` | Heavier validation gate. | Extends `agent-gate` with a coverage run and container smoke. |
| `make agent-fix` | Deterministic local fixes. | Formatting and import order only, with the locked tool versions. |
| `make agent-affected` | Diff-aware router. | Looks only at uncommitted and untracked files. Docs-only changes, or none, route to `agent-fast`; source, workflow, package, lockfile, or unknown changes route to `agent-gate`. After committing, run `agent-gate` yourself. |

## Offload Policy

- `agent-fast` is cheap and offline once the uv cache is filled. With an empty
  cache, its lock check and dependency sync download from the package index.
- All targets except `agent-doctor` run locally unless offload is requested. The
  variables below apply to each of them, also to `agent-fast` and `agent-fix`.
- Offload is explicit and fail-closed.
- `AGENT_REMOTE_HOST` enables explicit remote-host offload. The helper probes
  `ssh`; if the probe or remote command setup fails, the run fails closed. By
  default it runs the target in the same absolute path on that host;
  `AGENT_REMOTE_COMMAND` replaces the remote command.
- `AGENT_USE_DAGGER=1` enables explicit Dagger offload. The helper probes
  `dagger` and requires `AGENT_DAGGER_COMMAND`; if either is missing, the run
  fails closed. The command runs as written, whatever the target; this
  repository ships no Dagger module. Dagger wins if both offloads are set.
- hosted fallback is not allowed. An unavailable offload target never becomes a
  green hosted runner pass.

## Workflow Posture

Every workflow is classified in-file with a `localci-workflow-classification`
header:

- `protected-evidence`: hosted proof on pushes and pull requests. The CI pipeline
  runs `make agent-gate`; the container workflow builds and smoke-tests the image.
- `manual-only`: operator-triggered workflow kept for explicit orchestration.
- `offloaded`: workflow that delegates to an external owned surface.
- `retired`: preserved only to document a replaced workflow family.

## Examples

```bash
make agent-doctor
make agent-fast
make agent-gate
make agent-full
AGENT_REMOTE_HOST=tailnet-validator make agent-gate
AGENT_USE_DAGGER=1 AGENT_DAGGER_COMMAND='<your Dagger command>' make agent-full
```
