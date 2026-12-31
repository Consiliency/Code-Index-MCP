# Code-Index-MCP Testing Guide

## LOCALCI Command Contract

Use the repo-local `make agent-*` surface as the default validation interface:

- `make agent-doctor` reports local prerequisites plus whether Dagger or
  `AGENT_REMOTE_HOST` offload is configured.
- `make agent-fast` is the cheap gate, offline once the uv cache is filled: lock sanity,
  static checks, and focused docs/package truth.
- `make agent-gate` is the pre-PR gate and matches the substantive suite the
  protected GitHub Actions posture consumes.
- `make agent-full` extends `agent-gate` with heavier validation such as
  container smoke.
- `make agent-fix` runs deterministic local formatting fixes only.
- `make agent-affected` routes docs-only changes to `agent-fast` and routes
  source, workflow, package, lockfile, or unknown changes to `agent-gate`.
  It looks only at uncommitted and untracked files: after a commit it sees no
  changes and runs `agent-fast`, so run `make agent-gate` yourself.

Hosted GitHub Actions are minimal orchestration or protected evidence. Heavy
validation should stay local, use Dagger explicitly, or run on an owned
`AGENT_REMOTE_HOST`; silent hosted fallback is not allowed.

## Local Quality Gate Contract

Start from the canonical locked development environment:

```bash
uv sync --locked --extra dev --link-mode=copy
```

Run the affected tests while iterating, `make agent-gate` once before a pull request,
and `make agent-full` for the heavier local or explicitly offloaded story. The
expanded maintainer gate is `make alpha-release-gates`; it remains local and is
not invoked by ordinary pull-request workflows.

`make agent-gate` also needs the BAML 0.28.0 toolchain. Set `BAML_TOOLCHAIN` to
the path of its `baml-cli`, or have `baml` on `PATH`. `make agent-full` also
needs Docker.

`make alpha-mypy-ratchet` runs mypy on `mcp_server` and compares the result with
`config/mypy_baseline.json`. That committed artifact is keyed by module and
mypy error code: lower counts pass, while growth, new failing modules, new
error codes, malformed output, and `ignore_errors` switches fail. `make agent-gate`
runs the same comparison and also checks black, isort and flake8.

Default tests are hermetic. `tests/conftest.py` rejects unmarked TCP
connections; a test that intentionally uses a bounded local server or external
network must declare `@pytest.mark.requires_network`. Unix-domain IPC remains
available for local process tests. A refused external attempt fails the test even
when the code under test catches the error, and so does any native BAML function
that `tests/conftest.py` does not list as sending nothing, unless the call names a
client for a loopback server. Other native network clients, such as the grammar
downloader, are not seen by this check.

Provider credentials from your shell are removed before collection. A test that
must call a hosted provider needs `@pytest.mark.live_provider`, and it gets the
credentials back only when `RUN_REAL_WORLD_TESTS=1` is set and the run does not
use `-n`, because xdist workers do not get them. Child processes lose
the credentials too, but their connections are not checked.

Committed type evidence lives at `config/mypy_baseline.json`. Local coverage
evidence is generated at `coverage.xml` and `htmlcov/`; these generated files
remain untracked. Release and test commands report their result on stdout, so
operators who need durable run logs should redirect them to an untracked local
evidence directory.

## Table of Contents

1. [Test Layout](#test-layout)
2. [Test Configuration](#test-configuration)
3. [Running Tests](#running-tests)
4. [Watcher Tests](#watcher-tests)
5. [Plugin Tests](#plugin-tests)
6. [Performance Tests](#performance-tests)
7. [Test Coverage](#test-coverage)
8. [Continuous Integration](#continuous-integration)

## Test Layout

Most tests are files directly in `tests/`, named after what they test, for
example `tests/test_dispatcher.py` and `tests/test_python_plugin.py`.

```
tests/
├── test_*.py        # Most unit and component tests
├── conftest.py      # Shared fixtures, network and credential guards
├── docs/            # Checks of the documents
├── fixtures/        # Shared fixtures and sample files
├── integration/     # Tests across components, some need Docker
├── performance/     # Skipped unless RUN_PERFORMANCE_TESTS=1
├── post_migration/
├── real_world/      # Skipped unless RUN_REAL_WORLD_TESTS=1
├── root_tests/      # One old runner script, no tests
├── security/
└── smoke/
```

## Test Configuration

Python 3.14 or newer is required. The test dependencies are the `dev` extra in
`pyproject.toml`. `pytest.ini` holds the pytest settings and markers.
`asyncio_mode = auto` runs `async def` tests without a marker.

By default pytest leaves out tests marked `integration` or `slow`. It measures
coverage of `mcp_server`, writes `term-missing`, HTML and XML reports, and fails
when the total is below 35%. Add `--no-cov` when you run only some of the tests.

## Running Tests

Run these inside the locked environment, for example with `uv run --extra dev`:

```bash
# Default suite
pytest

# Also integration and slow tests; opt-in tests still need their variable
pytest -m ""

# One file, one class, one test
pytest tests/test_dispatcher.py --no-cov
pytest tests/test_watcher.py::TestReindexIntegration -m integration --no-cov
pytest tests/test_dispatcher.py::TestDispatcherInitialization::test_init_with_single_plugin --no-cov

# Tests whose name matches
pytest -k "test_index" --no-cov

# -m replaces the default selection, so repeat what you still want to leave out
pytest -m "integration and not slow" --no-cov

# Tests that need an authenticated gh
RUN_GH_AUTHENTICATED_TESTS=1 pytest -m requires_gh_auth --no-cov

# In parallel, stop at the first failure, last failures, debugger, slowest tests
pytest -n 2
pytest -x
pytest --lf --no-cov
pytest --pdb --no-cov
pytest --durations=10
```

## Watcher Tests

`tests/test_watcher.py::TestReindexIntegration` drives `_Handler` with a real
`EnhancedDispatcher`, `GitAwareIndexManager` and `SQLiteStore` in a temporary Git
repository, and checks the database after committed file changes. The tests are
marked `integration`, so the default run and `make agent-gate` leave them out.

With an `EnhancedDispatcher`, `_Handler` and `FileWatcher` change the index only
through the index manager. Without `index_manager` they log a warning and change
nothing. Pass the context of a registered repository and the manager:

```python
watcher = FileWatcher(
    root=workspace_path,
    dispatcher=dispatcher,
    ctx=repo_ctx,
    index_manager=index_manager,
)
watcher.start()
watcher.stop()
```

## Plugin Tests

Each plugin implements `IPlugin` in `mcp_server/plugin_base.py`: `supports`,
`indexFile`, `getDefinition`, `findReferences` and `search`. `indexFile` returns
a shard with `file`, `symbols` and `language`; each symbol has `symbol` and
`kind`. See `tests/test_python_plugin.py` and `tests/test_js_plugin.py`.

## Performance Tests

```bash
RUN_PERFORMANCE_TESTS=1 pytest tests/performance/ --no-cov -v

# pytest.ini disables benchmark timing, so enable it here
pytest tests/test_benchmarks.py -m benchmark --benchmark-enable --no-cov
```

## Test Coverage

### Coverage Configuration

Coverage configuration is canonical in `.coveragerc`. Do not duplicate the
primary coverage settings in `pyproject.toml` unless a later phase explicitly
re-freezes the contract.

### Running Coverage

```bash
# Measure the baseline before any threshold change
make coverage-baseline

# Generate the local/offloaded coverage report
make coverage

# Reject tracked or staged generated coverage outputs
make coverage-artifact-guard

# Routine validation ownership
make agent-full
```

### Coverage Limit

The only limit is the 35% total in `pytest.ini`, for plain `pytest` runs. `make coverage`
runs a fixed selection of tests without a threshold.

## Continuous Integration

### GitHub Actions Workflow

The protected hosted posture stays on `make agent-gate`. Codecov upload is not
part of the default COVERAGE contract, and any future hosted upload must be
restricted to a trusted event or manual dispatch with freshly generated
evidence. Until that proof exists, the badge remains deferred and coverage
artifacts stay local/offloaded only.
