"""FastMCP server assembly for the trading-agent harness.

Builds the server on the official ``mcp`` Python SDK and registers the tool
and prompt surface from :mod:`harness_mcp.tools` / :mod:`harness_mcp.prompts`.
All tools call :mod:`harness_core.api` (the transport-neutral orchestration
layer) and persist strategies via :mod:`harness_core.models` — no product
routers are involved.
"""
from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

SERVER_NAME = "trading-agent-harness"

INSTRUCTIONS = (
    "Trading-agent harness MCP server. Create, validate, backtest, gate, "
    "score, and iterate node-graph trading strategies.\n\n"
    "Typical loop:\n"
    "  1. get_node_catalog / describe_node to learn the building blocks.\n"
    "  2. create_strategy (optionally from a template via template_id or "
    "get_template), then add_node / wire_nodes / set_node_param, or set_graph "
    "with a complete graph.\n"
    "  3. validate_strategy until ok=true.\n"
    "  4. run_backtest (synthetic data works offline with "
    "KVANTS_FORCE_SYNTHETIC=1), then run_walk_forward and run_gates before "
    "trusting any result.\n"
    "  5. creation_score the metrics; record findings with append_brain_note.\n"
    "Higher-level: creation_affordances + creation_compile_recipe let you "
    "author strategies from compact recipes instead of raw graphs; "
    "import_pine / export_pine bridge TradingView Pine Script."
)


def _csv_env(name: str) -> list[str]:
    return [value.strip() for value in os.getenv(name, "").split(",") if value.strip()]


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


_LOCAL_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
_LOCAL_ORIGINS = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


def transport_security_settings(*, token_auth: bool) -> TransportSecuritySettings:
    """DNS-rebinding protection policy for the HTTP transport.

    Without bearer auth the server only ever binds loopback, so we pin the
    Host/Origin allowlist to localhost (plus ``HARNESS_MCP_ALLOWED_HOSTS`` /
    ``HARNESS_MCP_ALLOWED_ORIGINS`` CSV extensions). With bearer auth the
    token gates access and deployments sit behind arbitrary hostnames /
    reverse proxies, so rebinding protection is disabled — a rebound page
    still cannot call the server without the token.
    """
    if token_auth:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_dedupe(_LOCAL_HOSTS + _csv_env("HARNESS_MCP_ALLOWED_HOSTS")),
        allowed_origins=_dedupe(_LOCAL_ORIGINS + _csv_env("HARNESS_MCP_ALLOWED_ORIGINS")),
    )


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8010,
    token_auth: bool = False,
) -> FastMCP:
    """Build the harness FastMCP server with all tools and prompts registered.

    ``host`` / ``port`` only matter for the streamable-HTTP transport; the
    stdio transport ignores them.
    """
    mcp = FastMCP(
        name=SERVER_NAME,
        instructions=INSTRUCTIONS,
        host=host,
        port=port,
        transport_security=transport_security_settings(token_auth=token_auth),
    )

    # Late imports so the decorators run against this instance and importing
    # harness_mcp.server alone stays cheap for embedders.
    from harness_mcp import prompts, tools

    tools.register(mcp)
    prompts.register(mcp)
    return mcp
