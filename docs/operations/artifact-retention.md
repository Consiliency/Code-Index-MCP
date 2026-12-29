# Artifact Retention & Janitor Guide

This document provides operators with guidance on managing artifact retention and running the retention janitor CLI tool.

## Overview

The retention janitor is a CLI tool that deletes old GitHub releases. It is **operator-triggered** (not a daemon).

> **Warning**: it looks at **every** release of the repository, including software
> releases and drafts, not only index releases (`index-…` tags). Always read the
> `--dry-run` list first.

MRREADY keeps retention subordinate to rollout safety:

- inspect `mcp-index repository list -v` or
  `mcp-index artifact workspace-status` before pruning artifacts that may be
  needed for `local_only`, `publish_failed`, or `partial_index_failure`
  recovery;
- keep query semantics separate from retention decisions: non-ready repos still
  fail closed with `index_unavailable` and `safe_fallback: "native_search"`;
- the current multi-repo verdict remains `controlled rollout only`, so prefer
  conservative retention while beta rollout recovery still depends on artifact
  hydration.

### Protected Releases

The janitor **never deletes**:

- The release with the tag `index-latest` (pointer to the current code index)
- The release that GitHub marks as "Latest"
- The most recent N of the other releases, when `--keep-latest-n` or
  `MCP_ARTIFACT_RETENTION_COUNT` sets N to 1 or more

## Configuration

At least one of the two limits is required. Neither has a default: without both, the
command stops with `No retention criteria specified`.

| Option | Environment variable | Meaning |
|---|---|---|
| `--repo OWNER/REPO` (required) | `MCP_ARTIFACT_REPO` | GitHub repository |
| `--older-than-days N` | `MCP_ARTIFACT_RETENTION_DAYS` | Only delete releases older than N days |
| `--keep-latest-n N` | `MCP_ARTIFACT_RETENTION_COUNT` | Keep the N most recent releases regardless of age |
| `--dry-run` | — | List the candidates, delete nothing |

An option overrides its variable. With both limits, a release is deleted only if it is older
than N days **and** not among the most recent N. With only one limit, only that one applies:
`--keep-latest-n` alone deletes all other unprotected releases, however new they are.

### Authorization

The command runs the GitHub CLI, so `gh` must be installed and allowed to delete releases
in the repository. Log in with `gh auth login`, or set `GH_TOKEN` or `GITHUB_TOKEN`; a
classic token needs the `repo` scope.

## Running the Janitor

The command is part of `python -m mcp_server.cli`, not of `mcp-index`.

```bash
# List what would be deleted
python -m mcp_server.cli retention prune \
  --repo OWNER/REPO --older-than-days 30 --keep-latest-n 10 --dry-run

# Delete it
python -m mcp_server.cli retention prune \
  --repo OWNER/REPO --older-than-days 30 --keep-latest-n 10
```

As a scheduled job (one line; a crontab has no line continuation):

```
0 2 * * * . /etc/mcp-server/env && python -m mcp_server.cli retention prune --repo OWNER/REPO --older-than-days 30 --keep-latest-n 10 >> /var/log/mcp-retention.log 2>&1
```

Variables in that file must be exported.

## Output

A dry run prints `Candidates`, a real run prints `Deleted`:

```
Candidates (1):
  index-example-main-abc123  created=2026-07-01T00:00:00Z
```

`Candidates: none` or `Deleted: none` means that no release matches, or that all matches
are protected. One run looks at no more than 1000 releases.

On an error the command prints `Error: …` and `Aborted!`. The first failed deletion ends
the run; releases deleted before it are not listed. Run it again with `--dry-run` to see
what is left.

## Troubleshooting

### Missing permission (403)

Check the scopes of a classic token:

```bash
GH_TOKEN="$GITHUB_TOKEN" gh api -i user --silent | grep -i '^x-oauth-scopes:'
```

The list must contain `repo`.

### Rate limit exceeded (429)

The command does not wait or retry. Check the limit with `gh api rate_limit`, wait until
`reset`, then run it again.

## See Also

- `docs/configuration/ENVIRONMENT-VARIABLES.md`
- `mcp_server/artifacts/retention.py` and
  `mcp_server/artifacts/providers/github_actions.py` — janitor implementation
