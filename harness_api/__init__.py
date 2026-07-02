"""HTTP API service for the trading-agent harness.

A thin FastAPI layer over :mod:`harness_core.api` — every endpoint delegates
to the transport-neutral orchestration functions there. Run it with the
``harness-api`` console script (see :mod:`harness_api.__main__`).
"""
