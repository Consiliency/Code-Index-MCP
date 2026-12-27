# Git Hooks for Automatic Index Synchronization

`mcp-index-kit/hooks/` in the source checkout contains optional Git hooks that
keep an index up to date during normal Git work. The wheel does not include them.

## Hooks

All hooks do nothing unless the repository has a `.mcp-index.json`. They never
block the Git operation because of an index problem.

| Hook | What it does |
|---|---|
| `post-commit` | Runs `mcp-index repository sync` |
| `pre-push` | Runs `mcp-index artifact push --skip-if-current` |
| `post-checkout` | Compares the commit in `.mcp-index/.index_metadata.json` with the new branch. Registered builds do not write that file, so it reports no index even if one is ready; use `mcp-index repository list -v` |
| `post-merge` | Tries to download an index after a merge. This works only in a checkout that contains `mcp-index-kit/`; elsewhere it only prints a message |

`post-commit` uses the environment of the shell or tool that runs Git. Without a
semantic provider, set `SEMANTIC_SEARCH_ENABLED=false` there to skip semantic work.

With the default `MCP_ATTESTATION_MODE=enforce`, `artifact push` publishes only a
signed, prepared artifact, so `pre-push` cannot publish by itself; with
`warn` or `skip` it can. See
[Artifact Persistence](guides/artifact-persistence.md#publication-and-signing).

To download a published index, run
`mcp-index artifact pull --latest --repository <name>`.

## Installation

From a source install of Code-Index-MCP, run this inside the repository that should
get all four hooks. They go into the folder Git uses. A `core.hooksPath` folder
outside the worktree and its Git folder is refused, because other repositories may use
it. An existing hook of yours is renamed to `<hook>.backup.<timestamp>` and **stops
running** while ours is installed. Git LFS is one example: its `pre-push` hook uploads
files.

```bash
mcp-index repository init-hooks

# Remove them and put your own hooks back
mcp-index repository init-hooks --disable
```

The installer script is an alternative. It installs every hook except
`post-commit` and backs up existing ones. It ignores `core.hooksPath` and fails in
a linked worktree:

```bash
bash /path/to/Code-Index-MCP/mcp-index-kit/hooks/install-hooks.sh
```

## Turning the Hooks Off

Remove the hooks, or set one of these to `false` in `.mcp-index.json`:

- `enabled`: stops every hook, and all other indexing of the repository
- `repository_tracking.auto_sync_on_commit`: stops `post-commit`
- `auto_upload` or `artifact_sync.auto_upload`: stops `pre-push`
- `auto_download`: stops `post-merge` and `post-checkout`

The hooks also do nothing without a `.mcp-index.json`. Without `jq` they
cannot read these settings and run as if everything were `true`. Hooks
installed by an older version ignore `false`: run
`mcp-index repository init-hooks` again.

## Requirements

- Bash
- `mcp-index` on `PATH`; `pre-push` prefers `.venv/bin/mcp-index` in the repository
- `jq`, to read the settings in `.mcp-index.json`
- GitHub CLI (`gh`), authenticated, for artifact operations

## Troubleshooting

```bash
# Are the hooks installed and executable?
ls -la "$(git rev-parse --git-path hooks)"

# Skip hooks for one command
git -c core.hooksPath=/dev/null push

# Can the CLI reach GitHub?
gh auth status
```
