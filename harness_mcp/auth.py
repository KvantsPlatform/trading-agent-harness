"""Bearer-token auth for the harness MCP HTTP transport.

Single static token from ``HARNESS_MCP_TOKEN`` — the standalone harness is a
single-operator tool, so there is no per-user API-key table on this surface
(the product validated ``sk-kv-…`` keys against its APIKey rows; here the
operator IS the user). Constant-time comparison, applied as pure ASGI
middleware around the streamable-HTTP app.
"""
from __future__ import annotations

import hmac
import json
from typing import Any


class BearerTokenMiddleware:
    """Reject any HTTP request whose ``Authorization: Bearer`` doesn't match.

    Pure ASGI (no BaseHTTPMiddleware) so SSE / streamable-HTTP responses pass
    through unbuffered. Non-HTTP scopes (lifespan, websocket) pass through
    untouched — lifespan must run for the MCP session manager.
    """

    def __init__(self, app: Any, token: str) -> None:
        if not token:
            raise ValueError("BearerTokenMiddleware requires a non-empty token")
        self.app = app
        self._token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        supplied = ""
        for name, value in scope.get("headers") or []:
            if name == b"authorization":
                supplied = value.decode("latin-1")
                break
        scheme, _, credential = supplied.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            credential.strip(), self._token
        ):
            body = json.dumps({"error": "invalid_or_missing_bearer_token"}).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        await self.app(scope, receive, send)
