# Performance Tests

These tests are skipped unless `RUN_PERFORMANCE_TESTS=1`, and they do not work at
present: each one calls `dispatch()` on `EnhancedDispatcher`, which has no such method.

## Test Files

### test_document_indexing_performance.py
Tests document indexing speed and efficiency:
- **test_single_document_indexing_speed**: Measures indexing time for individual documents of various sizes
- **test_batch_indexing_throughput**: Tests throughput when processing multiple documents
- **test_concurrent_indexing_scalability**: Evaluates performance with concurrent indexing operations
- **test_large_file_indexing_performance**: Tests handling of large files (up to 10MB)
- **test_memory_usage_during_indexing**: Monitors memory consumption during indexing
- **test_incremental_update_performance**: Measures performance of document updates

### test_document_search_performance.py
Times `create_mock_search_results()`, a stand-in, not a real search:
- **test_search_query_latency**: Measures response times for various query types
- **test_query_optimization_effectiveness**: Evaluates query optimization techniques
- **test_cache_effectiveness**: Tests impact of caching on search performance
- **test_pagination_performance**: Measures performance with paginated results
- **test_concurrent_search_throughput**: Tests search under concurrent load
- **test_async_search_performance**: Evaluates asynchronous search operations

### test_document_memory_usage.py
Tests memory usage patterns and resource management:
- **test_memory_profile_document_processing**: Profiles memory during document processing
- **test_memory_leak_detection**: Detects potential memory leaks in repeated operations
- **test_resource_cleanup_effectiveness**: Verifies proper resource cleanup
- **test_garbage_collection_impact**: Measures GC impact on performance
- **test_memory_usage_under_concurrent_load**: Tests memory with concurrent processing
- **test_memory_pressure_handling**: Evaluates behavior under memory constraints

## Running Performance Tests

Run all performance tests:
```bash
RUN_PERFORMANCE_TESTS=1 pytest --no-cov tests/performance/
```

Run specific test file:
```bash
RUN_PERFORMANCE_TESTS=1 pytest --no-cov tests/performance/test_document_indexing_performance.py
```

Run with detailed output:
```bash
RUN_PERFORMANCE_TESTS=1 pytest --no-cov -s tests/performance/
```
