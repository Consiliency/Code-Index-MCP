"""Server startup CLI commands."""

from __future__ import annotations

import os

import click


def _default_host() -> str:
    return os.getenv("MCP_SERVER_HOST", "127.0.0.1")


def _default_port() -> int:
    try:
        return int(os.getenv("MCP_SERVER_PORT", "8765"))
    except ValueError:
        return 8765


def _warn_rebuild_flag(ctx: click.Context, param: click.Parameter, value: bool) -> None:
    """Accept the flag, so existing client configurations still start."""
    if value:
        click.echo(
            "--rebuild-on-schema-mismatch has no effect. To rebuild a registered repository, "
            "run `mcp-index repository sync --force-full`.",
            err=True,
        )


@click.command("serve")
@click.option("--host", default=_default_host, show_default="env MCP_SERVER_HOST or 127.0.0.1")
@click.option(
    "--port",
    default=_default_port,
    type=int,
    show_default="env MCP_SERVER_PORT or 8765",
)
@click.option("--reload", is_flag=True, help="Enable auto-reload for development")
@click.option(
    "--rebuild-on-schema-mismatch",
    is_flag=True,
    default=False,
    hidden=True,
    expose_value=False,
    callback=_warn_rebuild_flag,
)
def serve(host: str, port: int, reload: bool) -> None:
    """Start the FastAPI admin/debug HTTP gateway, not the MCP Streamable HTTP transport."""
    from pathlib import Path

    import uvicorn

    os.environ.setdefault("MCP_INDEX_STORAGE_PATH", str(Path.home() / ".mcp" / "indexes"))
    os.environ.setdefault("MCP_SKIP_PLUGIN_PREINDEX", "true")

    click.echo(
        f"Starting FastAPI admin/debug gateway on http://{host}:{port} "
        "(not the MCP Streamable HTTP transport)"
    )
    # Middleware evaluates explicit proxy trust against the actual socket peer.
    uvicorn.run("mcp_server.gateway:app", host=host, port=port, reload=reload, proxy_headers=False)


@click.command("stdio")
@click.option(
    "--rebuild-on-schema-mismatch",
    is_flag=True,
    default=False,
    hidden=True,
    expose_value=False,
    callback=_warn_rebuild_flag,
)
def stdio() -> None:
    """Start the primary MCP client transport over STDIO (JSON-RPC over stdin/stdout)."""
    # This owns the process: SIGTERM ends it, even if a caller tries to carry on
    # afterwards. Embedding code should call run() instead.
    from mcp_server.cli.stdio_runner import run

    run(owns_process=True)
