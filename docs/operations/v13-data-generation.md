# Generation Operations

Applies to the accepted v13 DATA contract. `docs/validation/v13/DATA.json` binds
the verified source and installed artifacts. PILOT was accepted separately.

## Index And Recover

Use the registered checkout on its recorded tracked/default branch. Commit the
intended changes before indexing; do not transplant an index from another worktree.
Set `MCP_ALLOWED_ROOTS` and `MCP_REPO_REGISTRY` explicitly for isolated operation.
A registered index always lives in `<checkout>/.mcp-index`; `MCP_INDEX_STORAGE_PATH`
does not move it. Do not point an acceptance run at a fleet registry.

1. Register the intended repository with `mcp-index repository register <path>`.
2. Check `mcp-index repository status` and the query readiness response.
3. Use the `reindex` MCP tool for the registered repository. It rebuilds the whole
   repository if the index is stale or missing; `mcp-index repository sync` indexes
   only the changes when it can. Scoped repair cannot certify an unrelated commit or
   worktree.
4. Only rely on indexed answers when readiness is `ready`. While a newer commit is
   being indexed, STDIO and the Python client label answers from the previous one
   `stale_commit`. Otherwise use native search and retain the refusal reason while
   correcting branch, worktree or index.

Automatic watchers reconcile committed create/modify/delete/rename changes and
periodically sweep missed events. Untracked edits and dirty tracked contents are
not silently embedded. The generation writer handles ignored files and removals;
do not manually update file rows or delete SQLite sidecars.

After interruption, preserve the current registry, old generation and failed-stage
evidence. Stop or drain the owning runtime before maintenance, then retry the
registered rebuild. Never remove a live Qdrant lock or substitute a different
server. Metadata/provenance rejection needs corrected configuration or a validated
fresh generation, not a success stamp on existing vectors.

Publication prunes superseded generations by the rules in
[the state contract](../contracts/v13-state.md). Collections on a Qdrant server are
not removed with them: `mcp-index repository collections list` shows which are no
longer used, and `collections delete` deletes the ones you name.

## Artifact Commands

`mcp-index artifact push --repository <name> --validate --compress-only` prepares
a uniquely named archive of the registered generation without uploading it.
Validation opens SQLite read-only and checks integrity and foreign keys. An
omitted repository resolves the registered current directory where possible.
The legacy unregistered local-file path is not fleet provisioning acceptance.
With semantic search enabled, preparing an artifact is refused while the index is
marked semantic-incomplete: fix the cause and run `mcp-index repository sync`, or set
`SEMANTIC_SEARCH_ENABLED=false` to share the text only.

Publication needs separate authorization. In the default `enforce` mode a direct
`artifact push` is refused: run it with `--prepare-only`, sign the metadata digest,
then push with `--prepared-archive` and `--prepared-metadata`, as described in
[attestation](../security/attestation.md). `--skip-if-current` skips only a
commit already recorded as published, not a merely indexed commit. GitHub origin
selection follows the selected registered checkout, not the shell's unrelated
working directory. Prepared files are retained if signing or upload fails.

`artifact sync --repository <name>` reconciles the registered committed generation.
`artifact pull --latest --repository <name>` and workspace recovery require a
verified compatible artifact and use staged admission. An unsafe mismatch option
cannot override registered-generation identity or freshness. Report recovery from
the admitted registry commit, not the downloaded release header.

`local_only` means indexing succeeded without publication. `publish_failed` means
the artifact operation failed; it is not evidence that the local index failed.
`published` names the last acknowledged uploaded commit, which may become older
than current HEAD. Query readiness remains a separate gate in every case.

## Validation And Rollout

Run locked local gates and the DATA phase plan's named wheel/container, Qdrant and
offline suites. File/server Qdrant checks use synthetic deterministic vectors.
The estimate script `scripts/v13_pilot_estimate.py` is offline and reports the
serialized-byte upper bound; it does not spend the owner's inference allowance.

PILOT, accepted separately, enforced the local inference budget and checked PMCP and
browser workflows, latency and shutdown; see [pilot operations](v13-pmcp-pilot.md).
No fleet indexing, expanded support claim or publication is authorized by a local DATA pass.
