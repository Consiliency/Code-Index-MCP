# analyze-docs

Print the state of the documentation: files, agent instructions, architecture, plan and old notes. Run this command only when a person asks for it.

No block below writes, appends to or deletes a file. Give the result in your answer; do not save it in the repository.

## EXECUTION_SEQUENCE

### PHASE_1: FILES

```bash
git ls-files '*.md' | while read -r file; do
    case "$file" in
        *CLAUDE.md|*AGENTS.md) echo "AI_AGENT_CONTEXT: $file" ;;
        *README.md) echo "HUMAN_CONTEXT: $file" ;;
        *) echo "MIXED_CONTEXT: $file" ;;
    esac
done
```

### PHASE_2: AGENT_INSTRUCTIONS

Each `CLAUDE.md` points to the `AGENTS.md` beside it. Look for a pointer without a target, and for rules that contradict each other.

```bash
git ls-files '*CLAUDE.md' | while read -r file; do
    [ -f "$(dirname "$file")/AGENTS.md" ] || echo "NO AGENTS.md BESIDE: $file"
done
git ls-files '*AGENTS.md' '.cursor/rules/*.mdc'
```

### PHASE_3: ARCHITECTURE

Levels 1 to 3 of the C4 model are in Structurizr files (`*.dsl`), level 4 in PlantUML files (`*.puml`). Compare the names in them with the code.

```bash
git ls-files 'architecture/*.dsl' 'architecture/*.puml'
```

### PHASE_4: PLAN

```bash
cat ROADMAP.md docs/status/V14_EXECUTION.md
```

### PHASE_5: AI_DOCS

A file that was not changed for a long time is only a candidate. Check it against its official source.

```bash
git ls-files 'ai_docs/*.md' | while read -r file; do
    echo "$(git log -1 --format=%cs -- "$file") $file"
done | sort
```

## REPORT

For each problem give the file and line, what is wrong, and the code or source that shows it. Say what you did not check. A difference between architecture and code goes to a person; do not change the architecture files to hide it.

## SEE_ALSO

- Implementation details: `/docs/tools/documentation-commands.md`
- Workflow guide: `/docs/guides/documentation-workflow.md`
