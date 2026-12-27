# MCP Server Benchmark Suite

`BenchmarkSuite` times parts of the server on generated files and checks the
results against fixed targets. `BenchmarkRunner` runs the suite and writes reports.

This document covers only that suite. The folder also holds comparison tools
(`quick_comparison.py`, `mcp_comparison_benchmark.py`, `lexical_comparison.py`) and
the harness for the [frozen retrieval evaluation](../../benchmarks/retrieval_eval/README.md).

## Targets

| Metric | Target | Checked by the suite |
|--------|--------|----------------------|
| Symbol lookup | < 100 ms (p95) | Yes |
| Search | < 500 ms (p95) | Yes, with a text query |
| Semantic search | < 500 ms (p95) | No: the suite runs with semantic search off |
| Indexing speed | 10K files/minute | Yes: plugin parsing of 1,000 generated files |
| Memory usage | < 2 GB for 100K files | Yes: estimated from 10,000 files |

The suite also times a pattern query and repeated and unknown symbol lookups. It
does not check these against a target.

## Running Benchmarks

Use a source checkout with the `dev` extra:

```bash
uv sync --locked --extra dev
source .venv/bin/activate

# All benchmarks
pytest tests/test_benchmarks.py --benchmark-enable --benchmark-only --no-cov

# One benchmark
pytest tests/test_benchmarks.py -k "symbol_lookup" --benchmark-enable --benchmark-only --no-cov

# Save the results under .benchmarks/
pytest tests/test_benchmarks.py --benchmark-enable --benchmark-only --benchmark-autosave --no-cov
```

`--benchmark-enable` is needed because `pytest.ini` turns benchmarks off.

`python -m mcp_server.benchmarks.run_benchmarks` does not work at present: it
stops with an `ImportError`, because it imports plugin class names that do not
exist. `run_baseline` stops for the same reason. For the full suite use Python:

```python
from mcp_server.benchmarks import BenchmarkRunner
from mcp_server.plugins.js_plugin import Plugin as JavaScriptPlugin
from mcp_server.plugins.python_plugin import Plugin as PythonPlugin

runner = BenchmarkRunner()
result = runner.run_benchmarks([PythonPlugin(), JavaScriptPlugin()])

if all(result.validations.values()):
    print("All checked targets met")
else:
    print("Some targets missed:", result.validations)
```

For the same reason `run_indexing_benchmark()`, `run_search_benchmark()` and
`run_memory_benchmark()` of `BenchmarkRunner` return an error result at present.

## Output

`run_benchmarks()` writes to `benchmark_results/`, or to the directory given to
`BenchmarkRunner`:

- `benchmark_report.html` and `benchmark_summary.txt`: metrics, targets and errors
- `benchmark_YYYYMMDD_HHMMSS.json`: this run
- `benchmark_history.json`: all saved runs

Two more files are written only on request: `ci_metrics.json` by
`runner.export_for_ci(result)`, and `comprehensive_report.txt`, with the change from
the previous run, by `await runner.generate_benchmark_report()`.

## Comparing Runs

A saved run is compared with itself, so it never reports a regression. To compare
with the last saved run, do not save the new one:

```python
result = runner.run_benchmarks(plugins, save_results=False)
print(getattr(result, "regression_report", "no saved run"))
```

It lists every metric whose p95 changed by more than 10%.

Run benchmarks on an idle system. Memory figures include the Python interpreter.
