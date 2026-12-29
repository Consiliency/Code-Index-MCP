#!/usr/bin/env python3
"""
MCP Server CLI - Main entry point for command-line tools.

Usage:
    python mcp_cli.py index check-compatibility
    python mcp_cli.py repository sync --force-full
    python mcp_cli.py repository status
"""

import sys
from pathlib import Path

# Add project root to Python path
project_root = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(project_root))

# The command group loads the env files itself, in the same order as `mcp-index`.
from mcp_server.cli import cli

if __name__ == "__main__":
    cli()
