# Importing GitHub issue history

Run the command in a ready registered checkout or one of its subdirectories.
The working directory selects the local index. `--repo` selects the GitHub
source, which can be a different project.

```sh
mcp-index history ingest --repo owner/repo --label reflection
```

The command uses the locally configured `gh` CLI. It imports issue metadata
including the title, URL, labels, dates and state. The optional
`--include-body-learnings` flag requests bodies and saves extracted learning
text, which can itself be sensitive. Raw bodies are never stored. The command
reports counts and the storage destination without printing issue content.

One run fetches at most 200 issues and does not report when more match. Narrow it
with `--label`, `--state open|closed|all` (default `all`), or `--since` and
`--until` (last update, `YYYY-MM-DD`, inclusive), and run it again for the rest.

## Finding the imported records

Call `search_code` with a `query`, `source_type="history"` and optionally
`history_repos=["owner/repo"]` or `history_labels=["reflection"]`. Use
`include_source_metadata=true` to return the normalized records. These filters do
not work with `fuzzy=true`. The import creates lexical documents. It does not
generate summaries or embeddings, and semantic indexing skips these records.
Semantic readiness does not count them, so an import does not block semantic search,
and only text search finds them. In version 1.6.0 an import does block it.

For a registered checkout, a nonempty import stages a copy, validates it
and publishes a new generation. The JSON result reports
`storage_surface="registered_generation"` and the confirmed `index_generation`.
If the registration changes, the checkout is unavailable or publication
cannot be confirmed, check repository status and sync or rebuild as needed
before retrying. Sibling worktrees are unsupported.

An unregistered directory uses its own `.mcp-index/current.db`. This local
write does not register the directory. If an older CLI wrote to that file
after another generation became active, rerun the import from the ready
checkout with the desired filters. The command does not merge a detached
database into the published index.

## Updates and legacy records

A record is identified by GitHub repository, issue number and kind. Repeated
or older revisions count as skipped. A changed revision replaces the record
for that kind. Other kinds and issues outside the filter remain available.
The next nonempty import also replaces legacy kind-only IDs in the destination
and retires their ambiguous summary and vector links. Rebuilds retain the
imported documents.
