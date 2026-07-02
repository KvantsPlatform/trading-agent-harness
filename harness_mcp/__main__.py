"""``harness-mcp`` entry point: stdio by default, streamable HTTP with --http.

stdio (default):
    harness-mcp
    # agents launch this as a local subprocess; stdout carries the protocol,
    # logs go to stderr.

streamable HTTP:
    HARNESS_MCP_TOKEN=... harness-mcp --http --host 0.0.0.0 --port 8010
    # endpoint: http://<host>:8010/mcp  with  Authorization: Bearer <token>

Without ``HARNESS_MCP_TOKEN`` the HTTP transport refuses to bind anything but
loopback — an unauthenticated MCP server on a public interface would hand the
whole strategy workspace to the network.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import sys


def _is_loopback(host: str) -> bool:
    if host in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="harness-mcp",
        description=(
            "MCP server for the trading-agent harness "
            "(stdio by default; --http for streamable HTTP)."
        ),
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve streamable HTTP instead of stdio",
    )
    parser.add_argument(
        "--host",
        default=os.getenv("HARNESS_MCP_HOST", "127.0.0.1"),
        help="HTTP bind host (default 127.0.0.1; env HARNESS_MCP_HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("HARNESS_MCP_PORT", "8010")),
        help="HTTP bind port (default 8010; env HARNESS_MCP_PORT)",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("HARNESS_MCP_LOG_LEVEL", "info"),
        choices=["debug", "info", "warning", "error", "critical"],
        help="log level (default info)",
    )
    args = parser.parse_args(argv)

    # Import after arg parsing so `harness-mcp --help` never pays server
    # (or, transitively, engine) import cost.
    from harness_mcp.server import create_server

    token = os.getenv("HARNESS_MCP_TOKEN", "").strip()

    if not args.http:
        server = create_server(token_auth=False)
        server.run(transport="stdio")
        return 0

    if not token and not _is_loopback(args.host):
        print(
            f"refusing to bind {args.host}:{args.port} without HARNESS_MCP_TOKEN set — "
            "an unauthenticated MCP server must stay on 127.0.0.1. "
            "Set HARNESS_MCP_TOKEN or drop --host.",
            file=sys.stderr,
        )
        return 2

    import uvicorn

    server = create_server(host=args.host, port=args.port, token_auth=bool(token))
    app = server.streamable_http_app()
    if token:
        from harness_mcp.auth import BearerTokenMiddleware

        app = BearerTokenMiddleware(app, token)

    print(
        f"harness-mcp listening on http://{args.host}:{args.port}"
        f"{server.settings.streamable_http_path} "
        f"(auth: {'bearer token' if token else 'none — loopback only'})",
        file=sys.stderr,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
