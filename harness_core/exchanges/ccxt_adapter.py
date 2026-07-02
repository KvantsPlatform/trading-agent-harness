"""Unified CCXT exchange adapter — single source of truth.

Previously, exchange construction, credential mapping, and symbol
normalization were scattered across 4 files:
  - data_service/token_discovery.py (EXCHANGE_CONFIGS + make_exchange)
  - runtime/live_executor.py (_CCXT_ID + credential env)
  - data_service/ccxt_fetcher.py (symbol normalization)
  - broker_venue_catalog.py (cost profiles)

This module consolidates everything. To add a new exchange:
  1. Add a CCXTVenueConfig entry to VENUE_REGISTRY below
  2. That's it. The broker catalog, live executor, data fetcher, and
     token discovery all read from this registry.

Design notes:
  - Alpaca (stock broker) is NOT here — CCXT doesn't support traditional
    stock brokers. Alpaca stays on its own executor via alpaca-py.
  - Venues where CCXT class doesn't exist yet (aster, lighter) are marked
    with `ccxt_id=None`. They appear in the UI catalog for discovery
    purposes but deploy/execution is blocked with a clear error.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def is_rate_limit_error(exc: Exception) -> bool:
    """True for a venue rate-limit rejection (HTTP 429 / 418).

    ccxt raises ``RateLimitExceeded`` (and ``DDoSProtection`` on some venues)
    when the exchange throttles a request. We match by class NAME rather than
    importing ccxt's exception hierarchy — the convention used across the
    executor. Crucially a 429 is rejected BEFORE the order executes, so a retry
    cannot double-fill / double-place / double-close.
    """
    name = type(exc).__name__
    if "RateLimit" in name or "DDoSProtection" in name:
        return True
    text = str(exc)
    return "429" in text or "Too Many Requests" in text


def retry_on_rate_limit(fn: Callable[[], _T], *, attempts: int = 3, base_delay: float = 0.6) -> _T:
    """Run ``fn`` and retry ONLY on a venue rate-limit (429), with bounded
    exponential backoff.

    Hyperliquid's ``/exchange`` endpoint is weight-limited, so a burst of order
    actions (set_leverage + entry + SL + TP, or a pause/kill flatten's
    cancel + close) can trip a 429 even with ccxt's client-side
    ``enableRateLimit`` pacing. Because a 429 means the request never executed,
    retrying is safe — it keeps a transient throttle from refusing a valid entry
    or, worse, leaving a live position open (unclosed on pause) or unprotected
    (no exchange-side stop).

    Any NON-rate-limit error re-raises immediately (no retry); a persistent 429
    re-raises after ``attempts`` so the caller's existing error handling runs.
    """
    import time as _time

    delay = base_delay
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            if not is_rate_limit_error(exc) or i == attempts - 1:
                raise
            logger.warning(
                "[ccxt] rate-limited (429) — retry %d/%d in %.1fs: %s",
                i + 1, attempts - 1, delay, exc,
            )
            _time.sleep(delay)
            delay = min(delay * 2, 3.0)
    raise RuntimeError("unreachable")  # pragma: no cover — loop always returns/raises


@dataclass(frozen=True)
class CostProfile:
    """Fee / liquidity profile for a venue. Used by the backtest cost model."""
    taker_fee: float = 0.00055
    maker_fee: float = 0.0002
    funding_cadence_hours: float = 8.0
    min_lot_usd: float = 5.0
    typical_10min_adv_usd: float = 20_000_000
    impact_coefficient: float = 0.4
    default_slippage_bps_per_pct_adv: float = 2.0


@dataclass(frozen=True)
class CCXTVenueConfig:
    """Everything we know about a single exchange venue."""
    # Kvants venue id — stable identifier used across API, DB, frontend
    venue_id: str
    # Human-readable label for the UI
    label: str
    # "cex" | "dex" | "stock_broker" — drives dashboard page routing
    kind: str
    # CCXT exchange class name. None = not yet in CCXT.
    ccxt_id: str | None
    # Options passed to CCXT constructor (defaultType, subType, etc.)
    ccxt_options: dict[str, Any] = field(default_factory=dict)
    # Settlement currency for perp contracts
    settle_currency: str = "USDT"
    # Funding interval in hours (perps only)
    funding_interval_hours: float = 8.0
    # Exchange type label for the UI
    exchange_type: str = "CEX"
    # Credential fields the connect form prompts for
    credential_fields: tuple[str, ...] = ("api_key", "api_secret")
    # Env var mapping: venue_field → env var name
    env_var_map: dict[str, str] = field(default_factory=dict)
    # CCXT credential param names: venue_field → ccxt param
    ccxt_param_map: dict[str, str] = field(default_factory=dict)
    # Cost / fee profile
    cost_profile: CostProfile = field(default_factory=CostProfile)
    # Native timeframes this exchange supports directly
    native_timeframes: frozenset[str] = frozenset({
        "1m", "5m", "15m", "30m", "1h", "4h", "1d"
    })
    # Whether this venue supports testnet / demo mode via CCXT
    supports_demo: bool = False


class UnsupportedVenueError(Exception):
    """Raised when a venue isn't in CCXT or can't be constructed."""


class ExchangeClient:
    """Thin wrapper around a ccxt exchange instance with metadata."""

    def __init__(self, exchange: Any, config: CCXTVenueConfig) -> None:
        self.exchange = exchange
        self.config = config

    @property
    def venue_id(self) -> str:
        return self.config.venue_id

    def __getattr__(self, name: str) -> Any:
        """Proxy attribute access to the underlying ccxt exchange."""
        return getattr(self.exchange, name)


# ─── VENUE REGISTRY ─────────────────────────────────────────────────────────
# Single source of truth for all supported crypto venues.

VENUE_REGISTRY: dict[str, CCXTVenueConfig] = {}


def _register(cfg: CCXTVenueConfig) -> None:
    VENUE_REGISTRY[cfg.venue_id] = cfg


_register(CCXTVenueConfig(
    venue_id="binance",
    label="Binance",
    kind="cex",
    ccxt_id="binance",
    ccxt_options={"defaultType": "swap", "defaultSubType": "linear"},
    settle_currency="USDT",
    funding_interval_hours=8.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret"),
    env_var_map={"api_key": "BINANCE_API_KEY", "api_secret": "BINANCE_SECRET"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0004, maker_fee=0.0002, funding_cadence_hours=8.0,
        min_lot_usd=5.0, typical_10min_adv_usd=80_000_000,
        impact_coefficient=0.4, default_slippage_bps_per_pct_adv=1.5,
    ),
    native_timeframes=frozenset({
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w",
    }),
    supports_demo=True,
))

_register(CCXTVenueConfig(
    venue_id="bybit",
    label="Bybit",
    kind="cex",
    ccxt_id="bybit",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USDT",
    funding_interval_hours=8.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret"),
    env_var_map={"api_key": "BYBIT_API_KEY", "api_secret": "BYBIT_SECRET"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.00055, maker_fee=0.0002, funding_cadence_hours=8.0,
        min_lot_usd=5.0, typical_10min_adv_usd=40_000_000,
        impact_coefficient=0.4, default_slippage_bps_per_pct_adv=1.8,
    ),
    native_timeframes=frozenset({
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w",
    }),
    supports_demo=True,
))

_register(CCXTVenueConfig(
    venue_id="okx",
    label="OKX",
    kind="cex",
    ccxt_id="okx",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USDT",
    funding_interval_hours=8.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret", "passphrase"),
    env_var_map={"api_key": "OKX_API_KEY", "api_secret": "OKX_SECRET", "passphrase": "OKX_PASSPHRASE"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret", "passphrase": "password"},
    cost_profile=CostProfile(
        taker_fee=0.0005, maker_fee=0.0002, funding_cadence_hours=8.0,
        min_lot_usd=5.0, typical_10min_adv_usd=35_000_000,
        impact_coefficient=0.45, default_slippage_bps_per_pct_adv=2.0,
    ),
    native_timeframes=frozenset({
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "12h", "1d", "1w",
    }),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="kucoinfutures",
    label="KuCoin Futures",
    kind="cex",
    ccxt_id="kucoinfutures",
    ccxt_options={},
    settle_currency="USDT",
    funding_interval_hours=8.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret", "passphrase"),
    env_var_map={"api_key": "KUCOIN_API_KEY", "api_secret": "KUCOIN_SECRET", "passphrase": "KUCOIN_PASSWORD"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret", "passphrase": "password"},
    cost_profile=CostProfile(
        taker_fee=0.0006, maker_fee=0.0002, funding_cadence_hours=8.0,
        min_lot_usd=5.0, typical_10min_adv_usd=15_000_000,
        impact_coefficient=0.5, default_slippage_bps_per_pct_adv=2.5,
    ),
    native_timeframes=frozenset({
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w",
    }),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="kraken",
    label="Kraken",
    kind="cex",
    ccxt_id="kraken",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USD",
    funding_interval_hours=4.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret"),
    env_var_map={"api_key": "KRAKEN_API_KEY", "api_secret": "KRAKEN_SECRET"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0004, maker_fee=0.0002, funding_cadence_hours=4.0,
        min_lot_usd=10.0, typical_10min_adv_usd=20_000_000,
        impact_coefficient=0.45, default_slippage_bps_per_pct_adv=2.0,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"}),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="coinbase",
    label="Coinbase Advanced",
    kind="cex",
    ccxt_id="coinbase",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USD",
    funding_interval_hours=8.0,
    exchange_type="CEX",
    credential_fields=("api_key", "api_secret"),
    env_var_map={"api_key": "COINBASE_API_KEY", "api_secret": "COINBASE_SECRET"},
    ccxt_param_map={"api_key": "apiKey", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0006, maker_fee=0.0004, funding_cadence_hours=8.0,
        min_lot_usd=10.0, typical_10min_adv_usd=25_000_000,
        impact_coefficient=0.4, default_slippage_bps_per_pct_adv=2.0,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "1h", "6h", "1d"}),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="hyperliquid",
    label="Hyperliquid",
    kind="dex",
    ccxt_id="hyperliquid",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USDC",
    funding_interval_hours=1.0,
    exchange_type="DEX (perps)",
    credential_fields=("wallet_address", "api_secret"),
    env_var_map={"wallet_address": "HYPERLIQUID_WALLET_KEY", "api_secret": "HYPERLIQUID_SECRET"},
    ccxt_param_map={"wallet_address": "walletAddress", "api_secret": "privateKey"},
    cost_profile=CostProfile(
        taker_fee=0.00035, maker_fee=0.0001, funding_cadence_hours=1.0,
        min_lot_usd=10.0, typical_10min_adv_usd=25_000_000,
        impact_coefficient=0.5, default_slippage_bps_per_pct_adv=2.5,
    ),
    native_timeframes=frozenset({
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "8h", "12h", "1d", "3d", "1w",
    }),
    supports_demo=True,
))

_register(CCXTVenueConfig(
    venue_id="dydx",
    label="dYdX v4",
    kind="dex",
    ccxt_id="dydx",
    ccxt_options={"defaultType": "swap"},
    settle_currency="USDC",
    funding_interval_hours=1.0,
    exchange_type="DEX (perps)",
    credential_fields=("wallet_address", "api_secret"),
    env_var_map={"wallet_address": "DYDX_WALLET_KEY", "api_secret": "DYDX_SECRET"},
    ccxt_param_map={"wallet_address": "walletAddress", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0005, maker_fee=0.0002, funding_cadence_hours=1.0,
        min_lot_usd=10.0, typical_10min_adv_usd=15_000_000,
        impact_coefficient=0.5, default_slippage_bps_per_pct_adv=3.0,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "30m", "1h", "4h", "1d"}),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="gmx",
    label="GMX",
    kind="dex",
    # GMX doesn't have a standard CCXT class — it's an on-chain protocol.
    # Mark as None so we block deploy with a clear message.
    ccxt_id=None,
    ccxt_options={},
    settle_currency="USDC",
    funding_interval_hours=1.0,
    exchange_type="DEX (perps)",
    credential_fields=("wallet_address",),
    env_var_map={"wallet_address": "GMX_WALLET_KEY"},
    ccxt_param_map={"wallet_address": "walletAddress"},
    cost_profile=CostProfile(
        taker_fee=0.0007, maker_fee=0.0003, funding_cadence_hours=1.0,
        min_lot_usd=10.0, typical_10min_adv_usd=10_000_000,
        impact_coefficient=0.6, default_slippage_bps_per_pct_adv=4.0,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "1h", "4h", "1d"}),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="aster",
    label="Aster",
    kind="dex",
    # Aster DEX — not yet available in CCXT. Token discovery works via
    # fallback list; live execution is blocked until CCXT adds support.
    ccxt_id=None,
    ccxt_options={},
    settle_currency="USDT",
    funding_interval_hours=8.0,
    exchange_type="DEX (perps)",
    credential_fields=("wallet_address", "api_secret"),
    env_var_map={"wallet_address": "ASTER_WALLET_KEY", "api_secret": "ASTER_SECRET"},
    ccxt_param_map={"wallet_address": "walletAddress", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0005, maker_fee=0.0002, funding_cadence_hours=8.0,
        min_lot_usd=5.0, typical_10min_adv_usd=5_000_000,
        impact_coefficient=0.6, default_slippage_bps_per_pct_adv=3.5,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "1h", "4h", "1d"}),
    supports_demo=False,
))

_register(CCXTVenueConfig(
    venue_id="lighter",
    label="Lighter",
    kind="dex",
    # Lighter DEX — not yet in CCXT. Same story as Aster.
    ccxt_id=None,
    ccxt_options={},
    settle_currency="USDC",
    funding_interval_hours=1.0,
    exchange_type="DEX (perps)",
    credential_fields=("wallet_address", "api_secret"),
    env_var_map={"wallet_address": "LIGHTER_WALLET_KEY", "api_secret": "LIGHTER_SECRET"},
    ccxt_param_map={"wallet_address": "walletAddress", "api_secret": "secret"},
    cost_profile=CostProfile(
        taker_fee=0.0004, maker_fee=0.0001, funding_cadence_hours=1.0,
        min_lot_usd=10.0, typical_10min_adv_usd=5_000_000,
        impact_coefficient=0.6, default_slippage_bps_per_pct_adv=3.5,
    ),
    native_timeframes=frozenset({"1m", "5m", "15m", "1h", "4h", "1d"}),
    supports_demo=False,
))


# ─── PUBLIC API ──────────────────────────────────────────────────────────────


def get_venue_config(venue_id: str) -> CCXTVenueConfig | None:
    """Lookup a venue by its stable id. Returns None for unknown venues."""
    return VENUE_REGISTRY.get(venue_id)


def list_venue_configs() -> list[CCXTVenueConfig]:
    """All registered venue configs, ordered by kind then label."""
    return sorted(VENUE_REGISTRY.values(), key=lambda c: (c.kind, c.label))


def is_ccxt_supported(venue_id: str) -> bool:
    """True if the venue has a working CCXT class for live execution."""
    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        return False
    if cfg.ccxt_id is None:
        return False
    # Verify the class actually exists in the installed CCXT version
    try:
        import ccxt
        return hasattr(ccxt, cfg.ccxt_id)
    except ImportError:
        return False


def venue_credentials_from_env(venue_id: str) -> dict[str, str]:
    """Read the env vars for a venue and return them as ccxt-param-keyed dict.

    Used by the live executor subprocess — credentials are passed via env
    at spawn time (from the user's stored BrokerCredential row).
    """
    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        return {}
    out: dict[str, str] = {}
    for field_name, env_name in cfg.env_var_map.items():
        val = os.getenv(env_name, "")
        ccxt_param = cfg.ccxt_param_map.get(field_name, field_name)
        if val:
            out[ccxt_param] = val
    return out


def credential_to_env(venue_id: str, credential: Any) -> dict[str, str]:
    """Translate a stored BrokerCredential model into the env-var dict the
    worker subprocess receives. Replaces the per-venue if/elif chain in manage.py."""
    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        return {}
    out: dict[str, str] = {}
    for field_name, env_name in cfg.env_var_map.items():
        val = getattr(credential, field_name, None) or ""
        out[env_name] = val
    return out


def normalize_symbol(asset: str, venue_id: str) -> str:
    """Convert internal symbol format to the venue's expected CCXT format.

    Our canonical format is `BASE/QUOTE:SETTLE` (e.g. BTC/USDT:USDT).
    Venues settling in USDC need the rewrite: BTC/USDT:USDT → BTC/USDC:USDC.
    """
    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        return asset

    settle = cfg.settle_currency
    # Already in the right format
    if f":{settle}" in asset:
        return asset

    # Rewrite settlement currency
    # BTC/USDT:USDT → BTC/USDC:USDC for USDC-settled venues
    if ":" in asset:
        base_quote, _ = asset.rsplit(":", 1)
        if "/" in base_quote:
            base, _ = base_quote.split("/", 1)
            return f"{base}/{settle}:{settle}"
        return f"{base_quote}/{settle}:{settle}"

    # No colon — plain pair like BTC/USDT → BTC/USDC:USDC
    if "/" in asset:
        base, _ = asset.split("/", 1)
        return f"{base}/{settle}:{settle}"

    # Bare symbol like BTCUSDT → assume it's a base token
    return f"{asset}/{settle}:{settle}"


def create_exchange(
    venue_id: str,
    *,
    credentials: dict[str, str] | None = None,
    from_env: bool = False,
    demo: bool = False,
) -> ExchangeClient:
    """Build a properly-configured CCXT exchange client.

    Args:
        venue_id: Kvants venue identifier (e.g. "bybit", "hyperliquid")
        credentials: Dict of ccxt-param-keyed credentials (apiKey, secret, etc.)
        from_env: If True, read credentials from env vars instead
        demo: Enable testnet/sandbox mode if the venue supports it

    Raises:
        UnsupportedVenueError: If the venue isn't in CCXT or CCXT isn't installed
    """
    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        raise UnsupportedVenueError(
            f"Unknown venue: {venue_id!r}. "
            f"Supported: {', '.join(sorted(VENUE_REGISTRY.keys()))}"
        )
    if cfg.ccxt_id is None:
        raise UnsupportedVenueError(
            f"Venue {cfg.label!r} ({venue_id}) is not yet supported by CCXT. "
            "Live trading and token discovery require CCXT support. "
            "This venue is available for paper-mode simulation only."
        )

    try:
        import ccxt
    except ImportError as exc:
        raise UnsupportedVenueError(
            "CCXT library not installed. Run: pip install ccxt"
        ) from exc

    exchange_cls = getattr(ccxt, cfg.ccxt_id, None)
    if exchange_cls is None:
        raise UnsupportedVenueError(
            f"CCXT version {ccxt.__version__} does not include {cfg.ccxt_id!r}. "
            f"Upgrade: pip install --upgrade ccxt"
        )

    # Build credential params
    params: dict[str, Any] = {
        "enableRateLimit": True,
        # Explicit timeout (ms).  ccxt's default is 10s for most venues
        # but 30s for some — both can hang the worker if the venue is
        # unresponsive (Render dyno freeze, OpenRouter outage, exchange
        # maintenance).  20s is a reasonable cap: long enough for a
        # legitimate slow response, short enough that a stuck request
        # gets caught by our 30s-per-bar runtime cadence + the consecutive-
        # error budget instead of blocking forever.
        "timeout": 20_000,
        "options": dict(cfg.ccxt_options),
    }

    if from_env:
        creds = venue_credentials_from_env(venue_id)
    else:
        creds = credentials or {}

    params.update(creds)

    # Construct the exchange
    exchange = exchange_cls(params)

    # Enable demo/testnet mode
    if demo and cfg.supports_demo:
        if venue_id == "bybit":
            try:
                exchange.enable_demo_trading(True)
            except Exception:
                pass
        elif venue_id == "binance":
            try:
                exchange.set_sandbox_mode(True)
            except Exception:
                pass
        elif venue_id == "hyperliquid":
            exchange.options["testnet"] = True

    return ExchangeClient(exchange, cfg)


# ─── HELPERS FOR BACKWARD COMPAT ─────────────────────────────────────────────


def emergency_close_all(
    venue_id: str,
    *,
    api_key: str,
    secret: str,
    password: str | None = None,
    demo: bool = False,
    symbol: str | None = None,
) -> dict[str, Any]:
    """LEVEL 3 KILL — direct exchange close. Bypasses any strategy process.

    When ``symbol`` is given, only orders + positions for THAT symbol are
    touched.  Critical for multi-deployment accounts: if Strategy A (DOGE)
    and Strategy B (ETH) share a KuCoin account, killing A must NOT cancel
    B's open stop orders.  When ``symbol`` is None (legacy callers), the
    pre-2026-05-28 behavior of cancel-everything is preserved — that's
    the explicit "I want to nuke the account" mode.
    """
    return _emergency_close_all_impl(
        venue_id, api_key=api_key, secret=secret, password=password,
        demo=demo, symbol=symbol,
    )


def _emergency_close_all_impl(
    venue_id: str,
    *,
    api_key: str,
    secret: str,
    password: str | None = None,
    demo: bool = False,
    symbol: str | None = None,
) -> dict[str, Any]:
    """LEVEL 3 KILL — direct exchange close. Bypasses any strategy process.

    Cancels every open order and market-closes every open position for the
    account associated with the supplied credentials.  When `symbol` is
    set, scope to that symbol only.
    """
    report: dict[str, Any] = {
        "level": 3,
        "exchange": venue_id,
        "orders_cancelled": 0,
        "orders_failed": 0,
        "positions_closed": [],
        "positions_failed": [],
        "errors": [],
    }

    cfg = VENUE_REGISTRY.get(venue_id)
    if cfg is None:
        report["errors"].append(f"unknown venue: {venue_id}")
        return report
    if cfg.ccxt_id is None:
        report["errors"].append(
            f"{cfg.label} is not supported by CCXT — cannot execute emergency close. "
            "Check the exchange UI directly."
        )
        return report

    # Build credentials in the shape the venue expects
    creds: dict[str, str] = {}
    if api_key:
        creds[cfg.ccxt_param_map.get("api_key", "apiKey")] = api_key
        # For DEX venues, api_key slot carries the wallet address
        if "wallet_address" in cfg.credential_fields:
            creds[cfg.ccxt_param_map.get("wallet_address", "walletAddress")] = api_key
    if secret:
        creds[cfg.ccxt_param_map.get("api_secret", "secret")] = secret
    if password:
        creds[cfg.ccxt_param_map.get("passphrase", "password")] = password

    try:
        client = create_exchange(venue_id, credentials=creds, demo=demo)
        client.exchange.load_markets()
    except Exception as e:
        report["errors"].append(f"create_exchange: {e}")
        return report

    # Normalize the optional symbol filter against the venue (handles
    # Hyperliquid USDC settle rewrites etc.) so the comparison below
    # uses the same string the exchange returns.
    filter_symbol: str | None = None
    if symbol:
        try:
            filter_symbol = normalize_symbol(symbol, venue_id)
        except Exception:  # noqa: BLE001
            filter_symbol = symbol

    # Cancel all open orders.  When filter_symbol is set, fetch
    # only that symbol's orders and DEFENSIVELY re-filter on the
    # response (some ccxt adapters ignore the symbol arg).
    # Every venue call below is wrapped in retry_on_rate_limit: a flatten that
    # 429s must NOT silently leave the position open — a rate-limited close is
    # exactly how a paused deployment ends up orphaning a live position, which
    # then re-surfaces as reconcile drift on the next resume.
    try:
        if filter_symbol:
            open_orders = retry_on_rate_limit(lambda: client.exchange.fetch_open_orders(filter_symbol)) or []
            open_orders = [o for o in open_orders if (o.get("symbol") or "") == filter_symbol]
        else:
            open_orders = retry_on_rate_limit(lambda: client.exchange.fetch_open_orders()) or []
        for order in open_orders:
            try:
                retry_on_rate_limit(lambda o=order: client.exchange.cancel_order(o["id"], o["symbol"]))
                report["orders_cancelled"] += 1
            except Exception as e:
                report["orders_failed"] += 1
                report["errors"].append(f"cancel_order {order.get('id')}: {e}")
    except Exception as e:
        report["errors"].append(f"fetch_open_orders: {e}")

    # Close all open positions.  Same scoping as orders above.
    try:
        if filter_symbol:
            positions = retry_on_rate_limit(lambda: client.exchange.fetch_positions([filter_symbol])) or []
            positions = [p for p in positions if (p.get("symbol") or "") == filter_symbol]
        else:
            positions = retry_on_rate_limit(lambda: client.exchange.fetch_positions()) or []
        for pos in positions:
            contracts = abs(float(pos.get("contracts") or 0))
            if contracts == 0:
                continue
            close_side = "sell" if pos.get("side") == "long" else "buy"
            try:
                result = retry_on_rate_limit(lambda p=pos, cs=close_side, amt=contracts: client.exchange.create_order(
                    symbol=p["symbol"], type="market", side=cs,
                    amount=amt, params={"reduceOnly": True},
                ))
                report["positions_closed"].append({
                    "symbol": pos["symbol"], "side": pos["side"],
                    "quantity": contracts, "close_order_id": result.get("id"),
                })
            except Exception as e:
                report["positions_failed"].append({
                    "symbol": pos["symbol"], "side": pos["side"],
                    "quantity": contracts, "error": str(e),
                })
    except Exception as e:
        report["errors"].append(f"fetch_positions: {e}")

    return report
