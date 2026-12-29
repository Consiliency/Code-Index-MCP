# End-to-End Testing and Benchmarking

This guide covers how to validate indexing/retrieval end-to-end and benchmark MCP
against native retrieval methods (`grep`, `rg`, `glob`).

## Prerequisites

- Qdrant reachable (`http://localhost:6333` by default)
- Fireworks API key (required for every run), as `FIREWORKS_API_KEY` in the environment or in `.env.local`; `OPENAI_API_KEY` is not used
- For a comparison with your own server (`--local-openai-base`): its key, if it checks one, as `LOCAL_OPENAI_KEY` or `--local-openai-key`. It does not get the Fireworks key
- Voyage key configured when running commercial profile benchmarks

### Recommended Cloud Provider for Qwen

Use Fireworks AI for cloud-hosted Qwen embeddings:

- Base URL: `https://api.fireworks.ai/inference/v1`
- Model: `fireworks/qwen3-embedding-8b`
- Env key: `FIREWORKS_API_KEY`

Example shell setup:

```bash
export FIREWORKS_BASE=https://api.fireworks.ai/inference/v1
export FIREWORKS_API_KEY="<fireworks_api_key>"
export VOYAGE_API_KEY="<voyage_api_key>"
```

## 1) E2E Retrieval Validation

Run full retrieval validation on this repository:

```bash
uv run python scripts/run_e2e_retrieval_validation.py \
  --repo . \
  --max-files 5000 \
  --iterations 5 \
  --limit 5 \
  --qdrant-url http://localhost:6333 \
  --fireworks-base ${FIREWORKS_BASE:-https://api.fireworks.ai/inference/v1} \
  --qwen-model fireworks/qwen3-embedding-8b \
  --qwen-dim 4096 \
  --enable-voyage \
  --json-out /tmp/e2e_retrieval_validation.json \
  --md-out /tmp/e2e_retrieval_validation.md
```

Outputs:

- `/tmp/e2e_retrieval_validation.json`
- `/tmp/e2e_retrieval_validation.md`

Validated modes:

- `classic` (SQLite FTS)
- `bm25`
- `fuzzy`
- `semantic` (Qwen)
- `hybrid`
- semantic model comparison (Qwen vs Voyage)

## 2) MCP vs Native Benchmark

```bash
uv run python scripts/run_mcp_vs_native_benchmark.py --repo .

# Cloud Qwen + Voyage
uv run python scripts/run_mcp_vs_native_benchmark.py \
  --repo . \
  --max-files 5000 \
  --iterations 5 \
  --qdrant-url http://localhost:6333 \
  --fireworks-base ${FIREWORKS_BASE:-https://api.fireworks.ai/inference/v1} \
  --qwen-model fireworks/qwen3-embedding-8b \
  --qwen-dim 4096 \
  --enable-voyage \
  --out-json /tmp/mcp_vs_native_benchmark.json \
  --out-md /tmp/mcp_vs_native_benchmark.md
```

Outputs:

- `/tmp/mcp_vs_native_benchmark.json`
- `/tmp/mcp_vs_native_benchmark.md`

If the MCP half fails, the script still exits 0: check for `MCP pass rate: n/a%`
in the Markdown and `mcp.error` in the JSON.

Benchmark compares:

- MCP retrieval suite pass-rate
- `rg` pass-rate and latency
- `grep` pass-rate and latency
- `glob` filename-oriented baseline

## 3) Matrix Benchmark (Rerankers × Embeddings × Modes)

`scripts/run_matrix_benchmark.py` does not work at present: it calls the
dispatcher without the repository context that `search()` now requires.

Last results (2026-04-01, [matrix_benchmark.md](../benchmarks/matrix_benchmark.md)),
top-1 of 17 queries: voyage-code-3 and Qwen3-Embedding-8B reached 17 without a
reranker, with flashrank and with the cross-encoder; voyage-code-3 with the Voyage
reranker reached 15; BM25-only reached 12-13.

## 4) Interpreting Results

- If lexical pass-rate regresses: inspect BM25/FTS indexing and symbol upserts.
- If semantic pass-rate regresses: inspect embedding endpoint, profile dimensions, and vector collection.
- If hybrid regresses: tune BM25/semantic/fuzzy weights and top-k limits.
- If hybrid p95 remains high (>5s): inspect branch timeout logs and per-branch latency budgets.
