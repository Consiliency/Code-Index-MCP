# Document Processing Architecture

## Overview

This document describes how Markdown and plain text files are split, indexed and searched.

## Core Components

### 1. Base Document Plugin

`BaseDocumentPlugin` (`mcp_server/document_processing/base_document_plugin.py`) extends `SpecializedPluginBase`. It provides chunking at sentence boundaries, document structure, metadata and section hierarchy.

### 2. Markdown Plugin

`MarkdownPlugin` (`mcp_server/plugins/markdown_plugin/`) handles `.md`, `.markdown`, `.mdown`, `.mkd` and `.mdx`.

**Components:**
- `MarkdownParser`: a line parser for the common Markdown blocks, not a full CommonMark parser
- `SectionExtractor`: heading hierarchy and sections
- `MarkdownChunkStrategy`: chunking
- `FrontmatterParser`: YAML and TOML front matter

Some files get only a title and their headings as symbols, and no chunks from the plugin: files above 250000 bytes, and files with names such as `README`, `AGENTS`, `CHANGELOG` or `ROADMAP`. `MCP_LIGHTWEIGHT_DOC_INDEX=true` does this for all Markdown files, but only if the plugin sandbox is off.

### 3. Plain Text

The server uses `SimpleTextPlugin` (`mcp_server/plugins/simple_text_plugin.py`). It stores the text without language processing. In the default sandbox mode plain text is reported as `unsupported`; see `docs/SUPPORT_MATRIX.md`.

`PlainTextPlugin` in `mcp_server/plugins/plaintext_plugin/`, with sentence, paragraph and topic detection, is not registered with the plugin factory.

## Markdown Chunking

Chunks follow the sections of the document. Sizes are in estimated tokens: at most 500, at least 100, with an overlap of 50. For a document under 2000 tokens the limits go down to 300 and 50; from 10000 tokens they are doubled, up to 1000 and 200.

`MARKDOWN_MAX_CHUNK_TOKENS`, `MARKDOWN_MIN_CHUNK_TOKENS` and `MARKDOWN_OVERLAP_TOKENS` change these values, but only if the plugin sandbox is off: a sandboxed plugin gets no environment variables.

## Storage

Document chunks are stored in `code_chunks`, like code; see [data_model.md](data_model.md). The document title, sections and headings are stored as symbols.

## Search

- `search_code` searches the text index by default and the vectors with `semantic: true`.
- The HTTP gateway's hybrid search combines BM25 and fuzzy results, without vectors.
- Reranking is off by default. `RERANKER_TYPE` selects a reranker, for example `flashrank`.

The text sent for an embedding contains the file path, the symbol, its signature, some imports and calls, an optional summary and the chunk itself. It does not contain the neighbouring chunks.

`ContextualEmbeddingService` (`mcp_server/document_processing/contextual_embeddings.py`) can generate a context for each chunk with Claude, but the server does not use it.
