# Portable Index Management Architecture

## Overview

The portable index management system lets a repository share pre-built code indexes through GitHub. Indexes are published as signed GitHub Releases; see [Artifact Persistence and Recovery](../docs/guides/artifact-persistence.md).

## Architecture Goals

1. **Local Indexing**: Published indexes are built on developer machines
2. **Wide Compatibility**: For the supported languages, see the [support matrix](../docs/SUPPORT_MATRIX.md)
3. **GitHub Storage**: Publishes to GitHub Releases
4. **Explicit Sync**: Pull and push with `mcp-index artifact`
5. **Optional**: Can be disabled per repository

## System Components

### 1. MCP Index Kit (`mcp-index-kit/`)

Helper files, used from a Code-Index-MCP source checkout. `install.sh` adds the configuration, the ignore file and a workflow to a repository:

```mermaid
flowchart TD
  kit[mcp-index-kit/] --> install[install.sh]
  kit --> npm[package.json]
  kit --> py[setup.py]
  kit --> bin[bin/]
  kit --> scripts[scripts/]
  kit --> templates[templates/]
  kit --> hooks[hooks/]
  bin --> cli[mcp-index]
  scripts --> cli_py[cli.py]
  install --> wf[.github/workflows/mcp-index.yml]
  templates --> cfg[mcp-index.json]
  templates --> ignore[mcp-index-ignore]
  templates --> dl[download-index.sh]
```

That workflow builds a text index in GitHub Actions on pushes, pull requests and once a week, and uploads it as an unsigned `text-index-*` artifact. `mcp-index artifact pull` does not use these artifacts. To turn the workflow off, set the repository variable `MCP_INDEX_ENABLED` to `false`.

The kit's own CLI (`bin/mcp-index`, `scripts/cli.py`) is incomplete: its `build` cannot download an indexer and its `push` uploads nothing. Use the `mcp-index` command of the `index-it-mcp` package.

### 2. Index Discovery (`mcp_server/utils/index_discovery.py`)

Auto-detection mechanism for MCP servers:

```python
class IndexDiscovery:
    def is_index_enabled() -> bool
    def get_local_index_path() -> Optional[Path]
    def should_download_index() -> bool
    def download_latest_index() -> bool
    def get_index_info() -> Dict[str, Any]
```

### 3. Repository Structure

When initialized and indexed in a repository:

```mermaid
flowchart TD
  repo[your-repo/] --> cfg[.mcp-index.json]
  repo --> ignore[.mcp-index-ignore]
  repo --> gh[.github/workflows/mcp-index.yml]
  repo --> indexdir[.mcp-index/]
  indexdir --> readme[README.md]
  indexdir --> gen[generations/]
```

## Data Flow

### 1. Index Creation Flow

```mermaid
sequenceDiagram
    participant Dev as Developer Machine
    participant GH as GitHub Actions

    Dev->>Dev: 1) Build index locally
    Dev->>Dev: 2) Compress and write metadata
    Dev->>GH: 3) Sign the metadata digest in a workflow
    Dev->>Dev: 4) Verify signature and checksum
    Dev->>GH: 5) Upload as a draft release
    Dev->>GH: 6) Check the assets, then publish the release
```

### 2. Index Download Flow

```mermaid
sequenceDiagram
    participant Dev as New Developer
    participant GH as GitHub

    Dev->>Dev: 1) Clone and register the repository
    Dev->>GH: 2) List releases and Actions artifacts
    GH-->>Dev: 3) Download a candidate, those for the checked-out commit first
    Dev->>Dev: 4) Verify signature, checksum, repository, branch and commit
    Dev->>Dev: 5) Install as a new index generation
```

### 3. Server Auto-Detection

Only the HTTP gateway (`mcp-index serve`) downloads an index at startup, and only if `.mcp-index/` does not exist yet. The STDIO server uses the index of a registered repository and does not download one.

```mermaid
flowchart TD
    A[HTTP gateway startup] --> B[Check workspace for .mcp-index.json or .mcp-index/]
    B -->|Missing| Z[Use default index]
    B -->|Present| C[Check local index files]
    C -->|Found valid index| D[Use local index]
    C -->|Missing| E{Auto-download enabled?}
    E -->|No| Z
    E -->|Yes| F[Download from GitHub]
    F --> G[Validate + extract]
    G --> H[Initialize with resolved index path]
    D --> H
    Z --> H
```

## Configuration Schema

### `.mcp-index.json`

```json
{
  "version": "1.0",
  "enabled": true,
  "auto_download": true,
  "auto_upload": true,
  "github_artifacts": {
    "enabled": true
  }
}
```

`enabled: false` turns indexing off. `auto_download` and `github_artifacts.enabled` control the download at gateway startup. The kit's Git hooks also read `auto_download` and `auto_upload`; the upload of the pre-push hook is refused unless `MCP_ATTESTATION_MODE` allows unsigned archives. The server ignores the other keys that `install.sh` and the template write, such as `artifact_retention_days`, `max_size_mb`, `custom_excludes`, `indexing_options` and `semantic_search`. Put exclusions in `.mcp-index-ignore`.

## Security Considerations

1. **Index Content**: Contains the text of the indexed files; treat a published index like the source code
2. **Artifact Visibility**: Follows repository visibility (public/private)
3. **Validation**: Signature and SHA256 verification of downloaded indexes; see [attestation policy](../docs/security/attestation.md)
4. **API Keys**: Never stored in indexes, only in environment
5. **Access Control**: Uses GitHub permissions for artifact access

## Retention

Releases do not expire. See [Artifact Retention](../docs/operations/artifact-retention.md). The kit workflow keeps its `text-index-*` artifacts for 30 days after a push and for 7 days otherwise.

## Future Enhancements

1. **Index Diffing**: Only upload changed portions
2. **P2P Sharing**: Direct developer-to-developer transfer
3. **Cloud Providers**: S3, GCS, Azure Blob support (selecting one is refused today)
4. **Index Metrics**: Usage analytics and optimization
