# Performance Requirements

> **These are targets from June 2025, not measured results and not release gates.** `mcp_server/benchmarks/benchmark_suite.py` holds the targets for symbol lookup, search, code search, index status, indexing speed and memory.

## Overview
This document defines the performance requirements and targets for Code-Index-MCP, including SQLite-based indexing, Qdrant vector search, and multi-language plugin management.

## Response Time Requirements

### API Endpoints
- **Symbol Lookup**: < 100ms (p95)
- **Semantic Search**: < 500ms (p95)
- **Code Search**: < 200ms (p95)
- **Index Status**: < 50ms (p95)
- **Context Analysis**: < 300ms (p95)
- **Dependency Graph**: < 500ms (p95)
- **Impact Analysis**: < 400ms (p95)

### Background Operations
- **File Indexing**: 10,000 files/minute
- **Incremental Update**: < 100ms per file
- **Embedding Generation**: < 1s per file
- **Cache Hit Ratio**: > 80%

## Scalability Requirements

### Capacity
- **Maximum Files**: 1M+ files per repository
- **Maximum File Size**: 10MB per file (`MCP_MAX_FILE_SIZE_BYTES`); larger files are skipped
- **Concurrent Users**: 100+ simultaneous queries
- **Language Support**: see `docs/SUPPORT_MATRIX.md`
- **Plugin Instances**: Lazy-loaded, cached per language

### Resource Limits
- **Memory Usage**: < 2GB for 100K files
- **CPU Usage**: < 50% during idle
- **Network**: Minimal, local-first design

## Reliability Requirements

### Availability
- **Uptime Target**: 99.9% (local service)
- **Recovery Time**: < 5 seconds
- **Data Durability**: No data loss on crash
- **Graceful Degradation**: Fallback to fuzzy search

### Error Handling
- **Error Rate**: < 0.1% of requests

## Optimization Strategies

### Caching
- **Query Cache** (HTTP gateway only): 1000 entries by default
- **Result Cache** (HTTP gateway only): 10 minutes for searches, 30 minutes for symbol lookups

### Indexing
- **Incremental Updates**: Only changed files
- **Batch Operations**: Group small files

### Search Optimization
- **Index Pruning**: Remove outdated entries
- **Fuzzy Matching**: Trigram indexes
- **Semantic Search**: Approximate nearest neighbor

## Monitoring and Alerting

### Key Metrics
- Response time percentiles (p50, p95, p99)
- Request rate and error rate
- Cache hit/miss ratios
- Indexing throughput
- Memory and CPU usage

### SLOs (Service Level Objectives)
- 95% of symbol lookups < 100ms
- 95% of searches < 500ms
- 99.9% availability
- < 0.1% error rate

### Benchmarks
- Regular performance testing
- Load testing with realistic workloads
- Regression detection
- Capacity planning

## Performance Budget

### Frontend (API)
- Authentication: 10ms
- Validation: 5ms
- Routing: 5ms
- Business Logic: 50-400ms
- Serialization: 10ms

### Backend (Processing)
- Plugin Factory: 5ms (cached), 50ms (first load)
- Tree-sitter Parsing: 30-100ms/file (varies by language)
- Index Update: 20ms/file
- Embedding Generation: 200-500ms/file (Voyage AI)
- Vector Search: 50ms (Qdrant ANN)
- Hybrid Search: 150ms (FTS5 + Vector)
- Query Cache Lookup: < 1ms
- Language Detection: < 5ms

## Multi-Language Optimization Strategies

### Plugin Management
- **Lazy Loading**: Load language parsers only when needed
- **Instance Pooling**: Reuse parser instances across requests
- **Memory Limits**: plugin workers that are idle for 15 minutes are closed (`MCP_PLUGIN_IDLE_TIMEOUT_SECONDS`)

### Multi-Language Performance
- **Batch Processing**: Group files by language for efficiency

## Implementation Guidelines

1. **Profile First**: Measure before optimizing
2. **Cache Aggressively**: Plugin instances, queries and results
3. **Parallelize**: Use all cores for multi-language processing
4. **Stream Results**: Don't load everything in memory
5. **Index Smartly**: Language-specific optimization strategies
6. **Monitor Continuously**: Track per-language performance metrics
