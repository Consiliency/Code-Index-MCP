# Index Manifest Contract

## Location and format
- A JSON manifest lives next to each SQLite index file (for example `code_index.db.manifest.json`).
- Manifests are written via `IndexManager.write_index_manifest` or `IndexDiscovery.write_index_manifest` and read with `IndexManager.read_index_manifest`.
- The manifest captures:
  - `schema_version`: semantic version string for the SQLite schema.
  - `embedding_model`: identifier for the embedding model used to populate vector content.
  - `creation_commit`: git commit hash the index was generated from (if available).
  - `content_hash`: SHA256 hash of the SQLite file for integrity validation.
  - `created_at`: ISO8601 timestamp when the manifest was written.

## Version-selection contract
When multiple indexes are available, selection follows this order:
1. Prefer indexes whose manifest matches both the requested `schema_version` and `embedding_model`.
2. If no exact match exists, prefer matching `schema_version` even if the embedding model differs, and emit a warning.
3. If no schema match exists, prefer matching `embedding_model` with a warning about the schema mismatch.
4. If nothing matches or a manifest is missing, fall back to the first valid index candidate and warn that the manifest contract could not be honored.

Requests are provided via `IndexDiscovery.get_local_index_path(requested_schema_version=..., requested_embedding_model=...)`, which delegates to `IndexManager.select_best_index` for the actual choice. The selection warnings are logged via the standard MCP server logger.

## Content integrity
`IndexManager.write_index_manifest` automatically computes the SHA256 `content_hash` for the target SQLite database. Downstream tools may use this hash to confirm the manifest matches the on-disk file when loading cached artifacts.

## Artifact metadata contract (full and delta)
Artifact payloads published via CI or runtime direct publish must include
`artifact-metadata.json` with:
- `repo_id`: stable v3 repository identity
- `source_repository`: `owner/name` of the GitHub repository in lower case; left
  out if the checkout's `origin` is not the repository published to
- `tracked_branch`: tracked/default branch represented by the artifact
- `commit`: commit represented by artifact contents
- `schema_version`: artifact/index schema version
- `semantic_profile_hash`: SHA256 over sorted semantic profile ids and compatibility fingerprints, or `lexical-only`
- `artifact_type`: `full` or `delta`
- `base_commit`: required for `delta`, null for `full`
- `target_commit`: commit represented by artifact contents
- `checksum`: SHA256 of archive payload
- `compatibility.schema_version` and `compatibility.embedding_model`
- `manifest_v2`: canonical manifest payload carrying the same identity fields

Runtime direct publish to GitHub Releases must persist a durable asset set on
the SHA-keyed release:
- the compressed archive payload (`*.tar.gz`)
- `artifact-metadata.json`
- a checksum sidecar (`*.sha256`) whose first token is the archive SHA256
- an attestation sidecar (`*.attestation.jsonl`) when attestation material exists

`index-latest` is only a pointer release. It may move only after the SHA-keyed
release already contains the required durable assets and those assets satisfy
the same metadata, checksum, schema, branch, commit, and semantic-profile
checks as other restore flows.

Delta artifacts must also include a `delta-manifest.json` containing:
- `delta_schema_version`
- `base_commit` and `target_commit`
- ordered `operations` (`add`, `modify`, `delete`)
- `checksums` for changed file payloads

Consumers must fail closed when required metadata is missing, checksums do not match,
the repository or tracked branch differs (`source_repository` when present,
otherwise `repo_id`), the schema version is unknown, the commit is stale, or the
semantic profile hash is incompatible. Legacy release names such as
`index-latest`, `index-*`, `mcp-index-*`, and root-level `code_index.db` are only
candidate discovery or compatibility inputs; they are never sufficient without
metadata validation.

## Canonical P31 artifact identity

Canonical artifact ids use:

```text
mcp-index-<repo_id>-<tracked_branch>-<short_commit>-<semantic_profile_hash>-<artifact_type>
```

`repo_id` and `tracked_branch` are sanitized for transport names. The archive
must hydrate the lexical SQLite index to `.mcp-index/current.db`. Metadata,
semantic profile metadata, and vector state live under the same `.mcp-index`
directory. Root-level `code_index.db` is read/write compatibility only.

`tracked_branch` is the canonical field. The legacy `branch` field may be
emitted as a duplicate alias during migration, but consumers normalize to
`tracked_branch`.

S3, GCS, and Azure artifact providers are not production-selectable until their
provider implementations exist. `auto` routing skips unimplemented providers.
