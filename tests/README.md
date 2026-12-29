# Code-Index-MCP Test Suite

This directory contains the comprehensive test suite for the Code-Index-MCP project.

## Test Structure

The main files, out of about 300:

- `conftest.py` - Pytest configuration and shared fixtures
- `test_gateway.py` - Tests for FastAPI endpoints and API gateway
- `test_dispatcher.py` - Tests for plugin routing and caching logic
- `test_sqlite_store.py` - Tests for SQLite persistence layer
- `test_watcher.py` - Tests for file system monitoring
- `test_python_plugin.py` - Tests for Python language plugin

## Running Tests

### Quick Start

```bash
# Install dependencies (Python 3.14) and activate the environment
uv sync --locked --extra dev
source .venv/bin/activate

# Run the default tests: all except `integration` and `slow`, with coverage
pytest

# Run one file
pytest --no-cov tests/test_dispatcher.py
```

### Using Make

```bash
# Run the default tests without `benchmark`
make test

# Run the default tests with an HTML coverage report
make test-all
```

### Test Categories

Markers in use:

- `integration` - Tests requiring external resources
- `slow` - Tests that take >1s to run
- `benchmark` - Performance benchmarks
- `performance` - See `performance/README.md`
- `requires_network` - May open network connections; in other tests they are refused
- `live_provider` - May call a hosted provider; needs `RUN_REAL_WORLD_TESTS=1`
- `requires_gh_auth` - Needs a logged-in `gh`; set `RUN_GH_AUTHENTICATED_TESTS=1`

Run specific categories:

```bash
pytest --no-cov -m integration
pytest --no-cov -m slow
pytest --no-cov -m benchmark --benchmark-enable
```

`-m` replaces the default filter, so `-m "not slow"` adds the integration tests.
Without `--no-cov` a partial run usually fails the coverage threshold.

## Coverage Requirements

A run with coverage fails below 35%. Coverage reports are generated in:

- Terminal: Use `--cov-report=term-missing`
- HTML: `htmlcov/index.html`
- XML: `coverage.xml`

## CI/CD Integration

`ci-cd-pipeline.yml` runs on pushes to `main` and `develop`, on `v*` tags and on pull
requests to `main`. Its required job runs `make agent-gate` on Ubuntu with Python 3.14.
The semantic canary test runs beside it against a Qdrant container.
Tests on macOS and Windows, the real-world and performance suites, benchmarks and a
Trivy scan run only when started by hand, and cannot fail the run.
`container-registry.yml` builds and smoke-tests the image.

## Writing Tests

### Test Organization

```python
class TestComponentName:
    """Test suite for ComponentName."""
    
    def test_specific_behavior(self):
        """Test that component does X when Y."""
        # Arrange
        # Act
        # Assert
```

### Using Fixtures

Common fixtures from `conftest.py`:

```python
def test_with_sqlite(sqlite_store):
    """Test using SQLite store fixture."""
    # sqlite_store is a fresh SQLite instance
    
def test_with_mock_plugin(mock_plugin):
    """Test using mock plugin."""
    # mock_plugin is a Mock(spec=IPlugin)
    
def test_with_temp_files(temp_code_directory):
    """Test with temporary code files."""
    # temp_code_directory contains sample code files
```

### Performance Testing

```python
@pytest.mark.benchmark
def test_performance(benchmark_results):
    """Benchmark critical operations."""
    from tests.conftest import measure_time
    
    with measure_time("operation_name", benchmark_results):
        # Code to benchmark
        pass
```

## Troubleshooting

### Common Issues

1. **Import errors**: Run `uv sync --locked --extra dev`
2. **Fixture not found**: Shared fixtures are in `tests/conftest.py`; do not import them
3. **Slow tests**: Skipped by default
4. **Database errors**: `sqlite_store` is a new database file under `tmp_path` for each test

### Debug Mode

Run tests with verbose output and stop on first failure:

```bash
pytest -vvs -x
```

Use pytest's built-in debugger:

```bash
pytest --pdb
```

## Contributing

When adding new tests:

1. Follow existing naming conventions
2. Add appropriate markers (`@pytest.mark.slow`, etc.)
3. Include docstrings explaining what is tested
4. Run `make agent-lint-local` before committing