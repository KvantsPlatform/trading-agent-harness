"""Console entry point for the ``harness-api`` script.

Runs the FastAPI app in :mod:`harness_api.main` under uvicorn, honoring:

- ``HARNESS_API_PORT`` — listen port (default ``8000``).
- ``HARNESS_API_HOST`` — bind address (default ``0.0.0.0``; the docker-compose
  ``api`` service relies on a non-loopback bind).
- ``HARNESS_API_TOKEN`` — when set, every ``/api/*`` request must carry
  ``Authorization: Bearer <token>`` (enforced in :mod:`harness_api.main`).
  Set it before exposing the API beyond localhost.
"""
from __future__ import annotations

import os


def main() -> None:
    import uvicorn

    host = os.getenv("HARNESS_API_HOST", "0.0.0.0")
    port = int(os.getenv("HARNESS_API_PORT", "8000"))
    uvicorn.run("harness_api.main:app", host=host, port=port)


if __name__ == "__main__":
    main()
