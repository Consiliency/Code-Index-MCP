# Index Artifact Management Architecture

## Overview

The Index Artifact Management system shares prebuilt code indexes between clones of a GitHub repository. Indexing runs on developer machines. An index is published as assets of a signed GitHub Release; index archives in GitHub Actions artifacts can still be downloaded. See [Artifact Persistence and Recovery](../docs/guides/artifact-persistence.md) for the full procedure.

## Design Principles

1. **Zero GitHub Compute**: All indexing happens on developer machines
2. **Release Storage**: Publishes to GitHub Releases
3. **Simple Remote Sync**: Full artifact download when needed, local incremental reconciliation afterward
4. **Compatibility Checking**: Ensures indexes match local configuration
5. **Manual Cleanup**: Releases do not expire; see [Artifact Retention](../docs/operations/artifact-retention.md)

## Architecture Components

### 1. Local Components

#### Index Builder
- Runs on developer machines
- Leverages local compute resources
- The MCP server's watcher indexes committed changes of registered repositories

#### Artifact Manager
- `mcp_server/artifacts/artifact_upload.py`: Compresses, prepares and publishes indexes
- `mcp_server/artifacts/artifact_download.py`: Downloads, verifies and installs indexes
- `scripts/index-artifact-upload.py` and `scripts/index-artifact-download.py` are wrappers for these modules
- Handles checksum verification and compatibility checking

#### CLI Interface
- `mcp-index artifact push`: Prepare, or upload, a signed index
- `mcp-index artifact pull`: Download and install an index
- `mcp-index artifact recover`: Install the index of a given branch or commit
- `mcp-index artifact sync`: Pull if the registered repository has no index, then index its committed changes
- `mcp-index artifact list`: View available releases and Actions artifacts
- Also `info`, `cleanup` (deletes nothing; prints the prune command), `workspace-status`, `publish-workspace`, `fetch-workspace` and `reconcile-workspace`

### 2. GitHub Components

#### Actions Workflows
- `index-artifact-management.yml`: Validates one uploaded Actions artifact, started by hand
- `index-management.yml`: Started by hand; only prints how to validate an index locally

#### Storage Strategy
- GitHub Releases; downloads are limited to 2 GiB
- Compression with tar.gz (level 9)
- Releases stay until someone deletes them. `python -m mcp_server.cli retention prune` covers every release of the repository, including software releases, so run it with `--dry-run` first

### 3. Data Flow

```mermaid
flowchart LR
    subgraph DEV_A[Developer Machine A]
      A1[Code changes]
      A2[Local index rebuild]
      A3[Compression and metadata]
      A4[Signature check and upload]
      A1 --> A2 --> A3 --> A4
    end

    subgraph GH[GitHub]
      G1[(Release assets)]
    end

    subgraph DEV_B[Developer Machine B]
      B1[Download]
      B2[Signature, checksum and identity checks]
      B3[New index generation]
      B1 --> B2 --> B3
    end

    A4 -->|push| G1
    G1 -->|pull| B1
```

## Implementation Details

### Compression Strategy

1. **Archive Format**: tar.gz with compression level 9
2. **Files Included**:
   - `current.db`: SQLite database, including the text of the indexed files
   - `semantic-vectors.jsonl`: Exported vectors, only if the index has embeddings
   - `.index_metadata.json`: Embedding profile, only if the index has embeddings

3. **Files Beside the Archive**: `artifact-metadata.json`, a `.sha256` checksum file, and the signature bundle

4. **Exclusions**: Files that match `.gitignore` or `.mcp-index-ignore` are left out unless `--no-secure` is given

### Compatibility Management

1. **Metadata Tracking**:
   ```json
   {
     "timestamp": "2026-12-01T12:00:00Z",
     "commit": "abc123...",
     "tracked_branch": "main",
     "schema_version": "7",
     "checksum": "sha256 of the archive",
     "compatibility": {
       "embedding_model": "voyage-code-3",
       "embedding_dimension": 1024,
       "distance_metric": "cosine"
     }
   }
   ```
   This is an excerpt of `artifact-metadata.json`.

2. **Compatibility Checks**:
   - Repository, branch and commit
   - Index schema version
   - Embedding profile, if the index has embeddings

### Security Considerations

1. **Access Control**:
   - Artifacts inherit repository permissions
   - Upload and download use the GitHub CLI (`gh`), which must be signed in

2. **Data Integrity**:
   - SHA256 checksums for all archives
   - Signature required by default (`MCP_ATTESTATION_MODE=enforce`); see [attestation policy](../docs/security/attestation.md)
   - Verification before installation
   - Installed as a new index generation; the live database is not overwritten

## Usage Patterns

### Pattern 1: New Developer Onboarding
```bash
git clone <repository>
cd <repository>
mcp-index repository register .
mcp-index artifact pull --latest
mcp-index artifact sync
```

### Pattern 2: Publishing an Index
Only the tracked branch is indexed. With its commit pushed and checked out:
```bash
mcp-index repository sync
mcp-index artifact push --prepare-only
# Sign artifact-metadata.json; see docs/security/attestation.md
mcp-index artifact push \
  --prepared-archive /path/to/archive.tar.gz \
  --prepared-metadata artifact-metadata.json
```
By default, `mcp-index artifact push` without these options refuses to upload.

### Pattern 3: CI/CD Integration
- No workflow runs on pull requests or merges
- `index-artifact-management.yml` can validate one Actions artifact by hand

## Benefits

1. **Developer Experience**:
   - A new clone can start from a published index

2. **Resource Efficiency**:
   - Leverages developer hardware
   - Minimal GitHub Actions usage

3. **Scalability**:
   - Keeps remote transport simple by using whole-artifact snapshots
   - Uses local incremental indexing to avoid most rebuild cost

## Future Enhancements

1. **Local Branch Cache**: Cache a few recent branch-local reconciled snapshots if branch hopping becomes expensive
2. **P2P Sharing**: Direct developer-to-developer index sharing
3. **Cloud Cache**: CDN distribution for global teams
4. **Remote Delta Transport**: Revisit only if artifact size or pull frequency justifies the added complexity
