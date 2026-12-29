# update-docs

Compare the documentation with the code and correct it by hand. Run this command only when a person asks for it.

No block below writes, appends to or deletes a file; each one prints what to look at. Make every correction as an edit of its own, after you have checked the statement against the code.

## EXECUTION_SEQUENCE

### PHASE_0: START

If this prints anything, ask the person before you edit a file it names.

```bash
git status --short
```

### PHASE_1: AGENT_INSTRUCTIONS

```bash
# Every CLAUDE.md already points to the AGENTS.md beside it.
# Append to neither file and overwrite neither. Move a rule by hand if one is missing.
git ls-files '*CLAUDE.md' '*AGENTS.md'
```

Do not run `docs/scripts/ai-guidance-consolidate.sh`: it rewrites every `AGENTS.md` and drops each line without one of its keywords.

### PHASE_2: PLAN

```bash
# ROADMAP.md points to specs/phase-plans-v14.md. Do not append a template to it.
cat ROADMAP.md
```

### PHASE_3: ARCHITECTURE

`architecture/implementation-status.md` is a record of 2025-06-26. Leave it as it is. If the design and the code differ, tell the person; do not change the design to fit.

```bash
git ls-files architecture/
```

### PHASE_4: AI_DOCS

Oldest files first. Check each against its official source and edit it in place. Never replace a file with a template.

```bash
git ls-files 'ai_docs/*.md' | while read -r file; do
    echo "$(git log -1 --format=%cs -- "$file") $file"
done | sort
```

### PHASE_5: HUMAN_DOCUMENTATION

Read the documents that describe the code you were asked about. Run the commands they show, where that is safe.

```bash
git ls-files README.md CONTRIBUTING.md 'docs/*.md'
```

### PHASE_6: CHECK

```bash
echo "Changed files: $(git diff --name-only | wc -l)"
git diff --stat
git diff --check
```

Some texts are pinned by tests: run `pytest tests/docs --no-cov`.

## REPORT

Name each changed file, what was wrong and how you checked it. List what you did not check and what a person has to decide. Do not report a step as done that you did not do. Commit only if the person asked for it.

## SEE_ALSO

- Implementation details: `/docs/tools/documentation-commands.md`
- Workflow guide: `/docs/guides/documentation-workflow.md`
