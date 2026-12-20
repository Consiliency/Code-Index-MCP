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

## Finding the imported records

Search the local registration with `source_type="history"` and optionally
`history_repos=["owner/repo"]` or `history_labels=["reflection"]`. Use
`include_source_metadata=true` to return the normalized records. The import
creates lexical documents. It does not generate summaries or embeddings.
New or changed records can leave semantic readiness incomplete until
separate enrichment supplies current evidence.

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
