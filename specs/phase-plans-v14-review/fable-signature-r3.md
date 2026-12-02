# Fable seat — round 3 verdict

**SIGN.**

- Signed text: `decisions-r3.md`
- SHA256, computed by me on 2026-12-01: `7572744f2aee0b8fa327dd69ad5dd6b437770e9688f49df343c45c4b3e18631f` (matches the digest I was asked to review)
- Baseline: `bcc0f60` (HEAD re-checked)

## What changed from revision 2

I diffed `decisions-r2.md` against `decisions-r3.md`. Only the title line and item 2 differ; items 1, 3, 4 and 5 are byte-identical to the text I signed in round 2.

Item 2 now:

- requires every emitted structured result to validate against its own tool's declared `outputSchema`, not only search results;
- includes the shared execution failure wherever it is reachable;
- requires enumerating all catalog tools with output schemas, exercising their reachable handlers and shared error paths, and checking the client-visible envelopes;
- keeps the search-specific discriminator rule (exclude the two overlapping semantic refusal codes from the success branch only), now explicitly scoped to `search_code`.

The rest of item 2 (error codes, no raw exception detail, PMCP capture, hints, warmup) is unchanged.

## Why I sign

This closes Astra's round-2 objection and my own round-2 implementation note 1, which raised the same gap from the other side. The wording is the stronger of the two forms: it sets a rule over all tools with a schema and asks for enumeration, so a ninth tool added later is covered without another revision.

I checked the one factual claim the new text adds. The generic failure payload is built in the single shared `except` block at `mcp_server/cli/stdio_runner.py:1698-1713`, after the per-tool dispatch, and it interpolates the tool name. It is not search-specific, so "wherever reachable" is the right scope.

## Not verified

- The parenthetical "confirmed for search_code and list_plugins" rests on Astra's confirmation for `list_plugins`. I read the shared handler but did not trigger the failure on `list_plugins` or run a schema validator against any tool. The requirement does not depend on the parenthetical: the enumeration step will show which tools actually reach that path.
- SDK 2.3.0 behavior, real client behavior, and PMCP's dependence on current error codes remain unverified by me, as in rounds 1 and 2.

## Implementation notes

My round-2 note 1 is now part of the signed text. Notes 2 to 5 from `fable-signature-r2.md` stand unchanged and still do not condition the signature.
