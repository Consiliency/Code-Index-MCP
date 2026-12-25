#!/bin/bash
# Download the published index of the repository in the current directory.
#
# `mcp-index artifact pull` checks the signature, the repository, the commit and
# the content of an archive before it installs anything.

set -e

if ! command -v mcp-index > /dev/null 2>&1; then
    echo "Error: mcp-index is not installed. Run: pip install index-it-mcp" >&2
    exit 1
fi

if ! git rev-parse --git-dir > /dev/null 2>&1; then
    echo "Error: Not in a git repository" >&2
    exit 1
fi

if ! mcp-index artifact pull --latest; then
    echo "No index was installed. If this repository is not registered yet, run" >&2
    echo "'mcp-index repository register .' and try again. To build the index here" >&2
    echo "instead, run 'mcp-index repository sync' after that." >&2
    exit 1
fi
