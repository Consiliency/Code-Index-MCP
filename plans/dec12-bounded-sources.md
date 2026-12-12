# Project-specific source limits

1. Exercise two projects with the same Python path, including an ordinary
   nonempty integration package. Observe chunks, source symbols and text hits.
2. Scope the historical Code-Index Python and shell exceptions to a committed
   root policy. Preserve the existing reduced route for this project. Use one
   decision for admission, staging and indexing. Keep existing size limits and
   bounded structured-data handlers. Record the reduced route on the result.
3. Detect changes to the policy even when no code changes. Check real Git
   recomputation, the ordinary sandbox path and the original fixture inventory.

## Policy and limits

This repository opts in with a regular root file named `.mcp-index-bounded`
whose single line is `code-index-mcp-v1`. The fixed list of Python and shell
paths is in `mcp_server/indexing/admission.py`. This is a local memory
workaround for indexing this project. It does not change the generic file
size limit or activate disabled language plugins in unrelated repositories.
These specific files retain text and basic symbols with reduced chunk
coverage. Inspect `IndexResult.bounded_path_reason` to identify that route.

A commit adding, editing or removing the marker triggers full recomputation.
Older indexes that previously used these exceptions need a full rebuild to
recover ordinary chunks even when file contents are unchanged. Existing
Markdown and structured-data size controls are unchanged. No external
memory measurements or broad language acceptance are implied.
