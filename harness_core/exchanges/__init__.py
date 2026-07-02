"""Unified exchange adapter layer — single source of truth for CCXT integration.

All exchange construction, credential mapping, symbol normalization, and
venue metadata lives here. Consumers (live_executor, token_discovery,
ccxt_fetcher, emergency_close) import from this module.
"""
from harness_core.exchanges.ccxt_adapter import (
    CCXTVenueConfig,
    ExchangeClient,
    UnsupportedVenueError,
    create_exchange,
    get_venue_config,
    is_ccxt_supported,
    list_venue_configs,
    normalize_symbol,
    venue_credentials_from_env,
)

__all__ = [
    "CCXTVenueConfig",
    "ExchangeClient",
    "UnsupportedVenueError",
    "create_exchange",
    "get_venue_config",
    "is_ccxt_supported",
    "list_venue_configs",
    "normalize_symbol",
    "venue_credentials_from_env",
]
