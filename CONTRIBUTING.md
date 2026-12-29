# Contributing to Code-Index-MCP

Thank you for your interest in contributing to Code-Index-MCP! This document provides guidelines and instructions for contributing.

## Table of Contents
- [Code of Conduct](#code-of-conduct)
- [Getting Started](#getting-started)
- [Development Process](#development-process)
- [Submitting Changes](#submitting-changes)
- [Coding Standards](#coding-standards)
- [Testing](#testing)
- [Documentation](#documentation)
- [Adding a New Language Plugin](#adding-a-new-language-plugin)
- [Questions?](#questions)

## Code of Conduct

By participating in this project, you agree to abide by our [Code of Conduct](CODE_OF_CONDUCT.md):
- Be respectful and inclusive
- Welcome newcomers and help them get started
- Focus on constructive criticism
- Respect differing viewpoints and experiences

## Getting Started

### Prerequisites
- Python 3.14 or higher
- Git
- [uv](https://docs.astral.sh/uv/) and `make`
- Basic understanding of language parsing and indexing

### Setting Up Development Environment

1. **Fork the repository**
   ```bash
   # Click "Fork" button on GitHub
   git clone https://github.com/<your-username>/Code-Index-MCP.git
   cd Code-Index-MCP
   git remote add upstream https://github.com/Consiliency/Code-Index-MCP.git
   ```

2. **Install the locked dependencies and development tools**
   ```bash
   uv sync --locked --extra dev
   source .venv/bin/activate  # Linux/Mac
   # or
   .venv\Scripts\activate  # Windows
   ```

3. **Verify the setup**
   ```bash
   make agent-fast
   ```

## Development Process

### 1. Find or Create an Issue
- Check existing issues for something you'd like to work on
- Create a new issue if needed, describing the problem or feature
- Comment on the issue to indicate you're working on it

### 2. Create a Feature Branch
```bash
# Update your fork
git checkout main
git pull upstream main

# Create a new branch
git checkout -b feature/your-feature-name
# or
git checkout -b fix/issue-number-description
```

### 3. Make Your Changes
- Write clean, readable code
- Follow the coding standards
- Add tests for new functionality
- Update documentation as needed

### 4. Test Your Changes
```bash
# While working: run the affected tests (--no-cov: the coverage limit is meant for the whole suite)
pytest tests/test_python_plugin.py --no-cov

# Check formatting, import order, flake8 and new mypy findings
make agent-lint-local

# Repair formatting and import order
make agent-fix

# Once before a pull request: the gate that CI runs. It covers a fixed list of test
# files, not all of them, so run the tests your change affects as well
make agent-gate
```

`make agent-gate` also needs the BAML 0.28.0 toolchain: set `BAML_TOOLCHAIN` to its `baml-cli`. The [CI workflow](.github/workflows/ci-cd-pipeline.yml) shows the download. See [agent validation](docs/development/agent-validation.md) for all `make agent-*` commands.

### 5. Commit Your Changes
```bash
# Stage your changes
git add .

# Commit with a descriptive message
git commit -m "feat: add support for TypeScript parsing

- Implement TypeScript plugin using tree-sitter
- Add tests for TypeScript-specific features
- Update documentation

Fixes #123"
```

#### Commit Message Format
[Conventional Commits](https://www.conventionalcommits.org/) prefixes are welcome, not required:
- `feat:` new feature
- `fix:` bug fix
- `docs:` documentation changes
- `style:` formatting changes (no code change)
- `refactor:` code restructuring
- `test:` adding tests
- `chore:` maintenance tasks

## Submitting Changes

### 1. Push to Your Fork
```bash
git push origin feature/your-feature-name
```

### 2. Create a Pull Request
- Go to your fork on GitHub
- Click "New Pull Request"
- Select your branch
- Fill out the PR template
- Link related issues

### 3. PR Review Process
- Maintainers will review your code
- Address any feedback
- Once approved, your PR will be merged

## Coding Standards

### Python Style Guide
- Follow [PEP 8](https://peps.python.org/pep-0008/)
- Use type hints for all functions
- Maximum line length: 100 characters (set for Black and isort in `pyproject.toml`)

### Code Organization
```python
# Good example
from pathlib import Path

from mcp_server.plugin_base import IndexShard, IPlugin


class Plugin(IPlugin):
    """Plugin for one language.

    IPlugin also requires getDefinition, findReferences and search.
    """

    lang = "lang"

    def supports(self, path: str | Path) -> bool:
        """Return whether this plugin handles the file."""
        return Path(path).suffix == ".ext"

    def indexFile(self, path: str | Path, content: str) -> IndexShard:
        """Extract the symbols of a file.

        Args:
            path: Path to the file
            content: Text of the file

        Returns:
            The file, its symbols and its language
        """
        symbols = self._extract_symbols(content)
        return IndexShard(file=str(path), symbols=symbols, language=self.lang)
```

### Error Handling
```python
# Good error handling: log the problem and return what was found
try:
    symbols = self._extract_symbols(content)
except Exception as e:
    logger.error(f"Parsing failed for {path}: {e}")
    symbols = []
```

## Testing

### Writing Tests
```python
# tests/test_lang_plugin.py
import pytest
from mcp_server.plugins.lang_plugin import Plugin

class TestLangPlugin:
    @pytest.fixture
    def plugin(self):
        return Plugin()

    def test_index_simple_file(self, plugin):
        shard = plugin.indexFile("test.ext", "test content")

        assert "symbols" in shard
        assert shard["language"] == "lang"
```

### Test Coverage
- A full `pytest` run fails below 35% total coverage (`pytest.ini`)
- Test edge cases and error conditions
- Include integration tests

## Documentation

### Code Documentation
- Add docstrings to all public functions and classes
- Use Google-style docstrings
- Include examples in docstrings

### Updating Documentation
When making changes:
1. Update relevant AGENTS.md files
2. Update API documentation
3. Add entries to CHANGELOG.md

### Architecture Changes
If your changes affect architecture:
1. Update C4 diagrams in `architecture/`
2. Update architecture documentation
3. Include diagrams in PR description

## Adding a New Language Plugin

### Step-by-Step Guide

1. **Create plugin directory**
   ```bash
   mkdir -p mcp_server/plugins/lang_plugin
   touch mcp_server/plugins/lang_plugin/__init__.py
   touch mcp_server/plugins/lang_plugin/plugin.py
   ```

2. **Implement plugin class**
   ```python
   from mcp_server.plugin_base import IPlugin

   class Plugin(IPlugin):
       lang = "lang"
       # Implement supports, indexFile, getDefinition, findReferences and search
   ```
   Export the class in `__init__.py`: `from .plugin import Plugin`

3. **Add tests**
   ```bash
   touch tests/test_lang_plugin.py
   ```

4. **Update documentation**
   - Update `AGENTS.md` and `CLAUDE.md` in the plugin directory, where present
   - Add a row for a new language to `docs/SUPPORT_MATRIX.md`

5. **Register plugin**
   - Add the language and its file extensions to `LANGUAGE_CONFIGS` in `mcp_server/plugins/language_registry.py`
   - Import the class in `mcp_server/plugins/plugin_factory.py`, and add it to `SPECIFIC_PLUGINS` and its module to `SPECIFIC_PLUGIN_MODULES`

## Questions?

- Check [existing issues](https://github.com/Consiliency/Code-Index-MCP/issues)
- Read the [documentation](./docs/)

Thank you for contributing!