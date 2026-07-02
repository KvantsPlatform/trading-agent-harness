"""MCP server for the trading-agent harness.

Exposes the full create → validate → backtest → gate → score loop as MCP
tools so any MCP-capable agent (Claude Code, Codex, Cursor, custom loops)
can build and iterate node-graph trading strategies.

Transports:

- **stdio** (default) — ``harness-mcp``; the agent launches the server as a
  local subprocess. No auth: whoever can spawn the process owns the data dir.
- **streamable HTTP** — ``harness-mcp --http --port 8010``; bearer-token auth
  via ``HARNESS_MCP_TOKEN``. Without a token the server refuses to bind
  anything but 127.0.0.1.

Import ``harness_mcp.server.create_server()`` to embed the server, or run
``python -m harness_mcp`` / the ``harness-mcp`` console script.
"""
from __future__ import annotations

__all__ = ["create_server"]


def create_server(*args, **kwargs):  # noqa: ANN002, ANN003 - thin lazy re-export
    """Lazy re-export of :func:`harness_mcp.server.create_server`."""
    from harness_mcp.server import create_server as _create_server

    return _create_server(*args, **kwargs)
