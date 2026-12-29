# Code-Index-MCP Architecture Agent Configuration

This file defines the capabilities and constraints for AI agents working with the Code-Index-MCP architecture documentation.

## ARCHITECTURE_STATUS
Most diagrams date from June 2025 and may not match the current code. Check the source before
you rely on one. `docs/SUPPORT_MATRIX.md` states what is supported.

- **workspace.dsl**: system context, containers, 3 component views, 3 dynamic views and a
  system landscape. It has no deployment view.
- **level4/**: 43 PlantUML diagrams, 8 of them named `*_actual.puml`

## Agent Capabilities

### Architecture Understanding
- Interpret C4 model diagrams
- Understand system boundaries
- Analyze component relationships
- Evaluate architecture decisions

### Documentation
- Update architecture diagrams
- Maintain documentation
- Add new views
- Document decisions

### Analysis
- Review architecture changes
- Validate design decisions
- Check consistency
- Identify improvements

### Visualization
- Generate diagrams
- Update views
- Maintain consistency
- Export formats

## C4_MODEL_COMMANDS

### STRUCTURIZR_DSL_COMMANDS
```bash
# View architecture diagrams locally
docker run --rm -p 8080:8080 -v "$(pwd)/architecture":/usr/local/structurizr structurizr/lite

# Validate DSL syntax
docker run --rm -v "$(pwd)/architecture":/workspace structurizr/cli validate -workspace /workspace/workspace.dsl

# Export diagrams
docker run --rm -v "$(pwd)/architecture":/workspace -v "$(pwd)/output":/output structurizr/cli export -workspace /workspace/workspace.dsl -format plantuml -output /output
```

### PLANTUML_COMMANDS
```bash
# Generate PNG diagrams
find architecture/level4 -name "*.puml" -exec plantuml {} \;

# Generate SVG diagrams  
find architecture/level4 -name "*.puml" -exec plantuml -tsvg {} \;

# Validate PlantUML syntax
find architecture/level4 -name "*.puml" -exec plantuml -syntax {} \;
```

## ARCHITECTURE_ALIGNMENT_MAINTENANCE
- Maintain PlantUML diagrams when new components are added
- Ensure C4 levels remain synchronized with actual system structure

## Current Architecture State

1. **Unified C4 Model**
   - All levels in `workspace.dsl` (Structurizr DSL)
   - System Context, Container, Component views
   - Dynamic views for indexing, search and MCP request flows

2. **Language Support**
   - 47 languages in the registry (`mcp_server/plugins/language_registry.py`)
   - 15 of them have a plugin that runs in the default sandbox mode
   - Generic tree-sitter plugins need `MCP_PLUGIN_SANDBOX_DISABLE=1`
   - Plugin factory with lazy loading

3. **Key Components**
   - STDIO server as the primary MCP interface; FastAPI gateway for administration
   - Enhanced dispatcher with per-repository plugins
   - SQLite + FTS5 for symbols and text
   - Optional semantic search with Qdrant and a configured embedding provider

## Agent Constraints

1. **Architecture Updates**
   - Update `workspace.dsl` for C4 changes
   - Keep PlantUML diagrams in `level4/` current
   - Maintain consistency across all views
   - Document rationale for changes

2. **Language Support**
   - New languages via generic plugin
   - Enhanced plugins for complex languages
   - Update language registry configuration
   - Test with real-world repositories

3. **Performance Considerations**
   - Lazy loading for all plugins
   - Parallel processing support
   - Memory limits for parsers

4. **Quality**
   - Clear diagrams
   - Accurate representation
   - Complete documentation
   - Valid DSL syntax

## ESSENTIAL_COMMANDS

```bash
# Architecture Visualization
docker run --rm -p 8080:8080 \
  -v "$(pwd)/architecture":/usr/local/structurizr \
  structurizr/lite
# Then open: http://localhost:8080

# PlantUML Generation (if needed)
plantuml architecture/level4/*.puml

# DSL Validation
# Edit .dsl files and check browser refresh for syntax errors

# Architecture Documentation
find architecture/ -name "*.dsl" -o -name "*.puml" | sort
```

## CODE_STYLE_PREFERENCES

```dsl
# Structurizr DSL Style (discovered patterns)
# - Use descriptive identifiers
# - Consistent indentation (4 spaces)
# - Group related elements
# - Document relationships clearly

workspace "MCP Server" {
    model {
        person = person "Developer" "Uses Code-Index-MCP"
        softwareSystem = softwareSystem "Code-Index-MCP" {
            // Identifiers are camelCase
            apiGateway = container "API Gateway"
            dispatcher = container "Dispatcher"
        }
    }
}

# PlantUML Style (discovered patterns)
@startuml
!theme plain
skinparam componentStyle rectangle
skinparam linetype ortho
@enduml
```

## ARCHITECTURAL_PATTERNS

```bash
# C4 Model Levels
# Level 1: System Context - External interactions
# Level 2: Container - High-level technology choices  
# Level 3: Component - Internal structure
# Level 4: Code - Implementation details (PlantUML)

# Architecture File Patterns
workspace.dsl              # Levels 1 to 3 and the dynamic views
level4/*.puml              # Detailed component designs

# Dual Pattern: Planned vs Actual
api_gateway.puml           # Planned architecture
api_gateway_actual.puml    # Current implementation
```

## NAMING_CONVENTIONS

```bash
# DSL File: all levels are in one file
workspace.dsl

# PlantUML Files: {component}.puml, {component}_actual.puml
api_gateway.puml, api_gateway_actual.puml
dispatcher.puml, dispatcher_actual.puml
plugin_system.puml, plugin_system_actual.puml

# Identifiers: camelCase in DSL
apiGateway, pluginSystem, storageLayer

# Documentation: {topic}.md
data_model.md, security_model.md, performance_requirements.md
```

## DEVELOPMENT_ENVIRONMENT

```bash
# Docker: Required for Structurizr visualization
docker --version

# PlantUML: Optional for direct diagram generation
java -jar plantuml.jar

# Browser: View Structurizr diagrams
# Navigate to: http://localhost:8080

# File Organization
architecture/
├── workspace.dsl
├── level4/
│   ├── {component}.puml
│   └── {component}_actual.puml
└── *.md
```

## TEAM_SHARED_PRACTICES

```bash
# Architecture Updates: Where both exist, update the planned and the actual diagram
# DSL Editing: Validate syntax by checking browser refresh
# Documentation: Keep architecture docs in sync with implementation
# Version Control: Commit architecture changes with code changes

# Diagram Guidelines:
# - Clear component boundaries
# - Consistent styling across diagrams
# - Document technology choices
# - Show data flow and dependencies

# Architecture Reviews:
# - Verify planned vs actual alignment
# - Check for missing components
# - Validate security boundaries
# - Ensure scalability considerations
``` 