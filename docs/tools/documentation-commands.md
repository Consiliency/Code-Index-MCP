# Documentation Commands Implementation Guide
# Location: /docs/tools/documentation-commands.md

## Overview

`/analyze-docs` and `/update-docs` are instructions for an agent, in
`.claude/commands/`. Run them only when a person asks for it. Their shell blocks only
print; every change to a document is an edit the agent makes by hand. The
[workflow guide](../guides/documentation-workflow.md) shows how to use them.

## Command Summary

### `/analyze-docs`

- Sorts the tracked Markdown files into agent instructions, READMEs and others
- Finds a `CLAUDE.md` without an `AGENTS.md` beside it
- Lists the architecture files: Structurizr (`*.dsl`) for C4 levels 1 to 3, PlantUML
  (`*.puml`) for level 4
- Shows `ROADMAP.md` and `docs/status/V14_EXECUTION.md`
- Lists the files in `ai_docs/` by the date of their last commit

The result is in the agent's answer. No file is saved.

### `/update-docs`

- Shows uncommitted edits first
- Prints the files to compare with the code, then has the agent correct them one by one
- Moves no text between `CLAUDE.md` and `AGENTS.md`, adds no template to `ROADMAP.md`
  and makes no backup copies: Git is the backup
- Leaves the architecture files alone; a difference from the code is reported
- Ends with the number of changed files and the diff summary

## Not Used

`docs/scripts/ai-guidance-consolidate.sh` rewrites every `AGENTS.md` and drops each line
without one of its keywords. Neither command runs it.

## Privacy

- The agent's model provider sees the files it reads
- Web search sends queries to a search service
- The commands list only files tracked by Git

## Changing the Commands

1. Keep every block free of commands that change files
2. Try the blocks in a clone and check that `git status` stays empty
3. Update this guide and the workflow guide
