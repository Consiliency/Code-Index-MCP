# Documentation Update Workflow Guide
# Location: /docs/guides/documentation-workflow.md

## Overview

Two commands for Claude Code, in `.claude/commands/`, help to keep the documentation
true: `/analyze-docs` prints its state, and `/update-docs` leads an agent through
correcting it. Run them only when a person asks for it. Their shell blocks only print;
no block writes, appends to or deletes a file.

## Workflow Steps

### 1. Analyze

```bash
/analyze-docs
```

This lists the Markdown files, the agent instructions, the architecture files, the plan
and the age of each file in `ai_docs/`. The agent compares them with the code and
reports problems in its answer. It saves no file.

### 2. Decide

Read the report and say what to correct. Decide yourself where the architecture and the
code differ.

### 3. Correct

```bash
/update-docs
```

This will:
1. Show uncommitted edits, so that none is overwritten
2. List the `CLAUDE.md` and `AGENTS.md` files. Nothing is moved between them
   automatically; a missing rule is moved by hand
3. Show `ROADMAP.md`, which points to `specs/phase-plans-v14.md`. No section is added
4. List architecture files, `ai_docs/` and the other documents to check
5. Correct wrong statements one by one, each after a look at the code
6. Show the number of changed files and the diff summary

### 4. Review

- Read `git diff`. Git is the only backup: commit your own work before you start
- Run `pytest tests/docs --no-cov`, because tests pin some texts
- Commit with a clear message

## AI Platforms

- **Claude Code** reads `CLAUDE.md`, which points to the `AGENTS.md` beside it
- **Codex** reads `AGENTS.md`
- **Cursor** reads `.cursor/rules/*.mdc`
