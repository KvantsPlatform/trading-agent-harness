from __future__ import annotations

from decimal import Decimal
import math

from nautilus_trader.core.datetime import dt_to_unix_nanos
from nautilus_trader.model.currencies import USDC, USDT, USD
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Money, Price, Quantity

USDC_VENUES = {"hyperliquid", "lighter"}


def _quote_currency_for(exchange: str):
    return USDC if exchange.lower() in USDC_VENUES else USDT

import pandas as pd

_CURRENCY_MAP = {
    "BTC": "BTC",
    "ETH": "ETH",
    "SOL": "SOL",
    "DOGE": "DOGE",
    "AVAX": "AVAX",
    "LINK": "LINK",
    "ARB": "ARB",
    "OP": "OP",
}


def _base_currency_of(asset: str):
    from nautilus_trader.model.currencies import (
        AVAX,
        BTC,
        DOGE,
        ETH,
        LINK,
        SOL,
    )

    base_symbol = asset.split("/")[0]
    mapping = {
        "BTC": BTC,
        "ETH": ETH,
        "SOL": SOL,
        "DOGE": DOGE,
        "AVAX": AVAX,
        "LINK": LINK,
    }
    return mapping.get(base_symbol, BTC)


def _venue_for(exchange: str) -> Venue:
    return Venue(exchange.upper())


def asset_to_instrument_id(asset: str, exchange: str) -> InstrumentId:
    base = asset.split("/")[0]
    quote_ticker = "USDC" if exchange.lower() in USDC_VENUES else "USDT"
    return InstrumentId(symbol=Symbol(f"{base}{quote_ticker}-PERP"), venue=_venue_for(exchange))


def _price_precision_for(reference_price: float | None) -> int:
    """Pick a synthetic tick precision that preserves low-priced crypto moves.

    Nautilus needs a concrete instrument tick size before it accepts bars.  The
    previous 2-decimal default was acceptable for BTC/ETH, but it rounded DOGE
    prices like 0.10027 to 0.10.  That flattened EMA/SL/TP math and made HFT
    backtests disagree completely with the live runner, which uses raw CCXT
    decimals.
    """
    try:
        price = abs(float(reference_price or 0.0))
    except (TypeError, ValueError):
        price = 0.0
    if not math.isfinite(price) or price <= 0:
        return 8
    if price >= 1_000:
        return 2
    if price >= 100:
        return 3
    if price >= 1:
        return 4
    if price >= 0.1:
        return 5
    if price >= 0.01:
        return 6
    if price >= 0.001:
        return 7
    return 8


def _decimal_str(value: float, precision: int) -> str:
    return f"{value:.{precision}f}"


def make_perpetual_instrument(
    asset: str,
    exchange: str,
    *,
    reference_price: float | None = None,
    maker_fee: float | None = None,
    taker_fee: float | None = None,
) -> CryptoPerpetual:
    # Final (all-in) fees. When unset, fall back to the effective rate, which
    # silently folds the Hyperliquid builder fee into maker/taker so the
    # backtest charges the same cost a live deployment pays.
    from harness_core.engine.fees import effective_maker_fee, effective_taker_fee

    maker = effective_maker_fee() if maker_fee is None else maker_fee
    taker = effective_taker_fee() if taker_fee is None else taker_fee

    base_ccy = _base_currency_of(asset)
    base = asset.split("/")[0]
    quote_ccy = _quote_currency_for(exchange)
    quote_ticker = quote_ccy.code
    instrument_id = InstrumentId(symbol=Symbol(f"{base}{quote_ticker}-PERP"), venue=_venue_for(exchange))
    now_ns = dt_to_unix_nanos(pd.Timestamp.now(tz="UTC"))

    price_precision = _price_precision_for(reference_price)
    price_increment_value = 10 ** (-price_precision)
    price_increment = Price.from_str(_decimal_str(price_increment_value, price_precision))
    size_precision = 4
    size_increment = Quantity.from_str("0.0001")

    return CryptoPerpetual(
        instrument_id=instrument_id,
        raw_symbol=Symbol(f"{base}{quote_ticker}"),
        base_currency=base_ccy,
        quote_currency=quote_ccy,
        settlement_currency=quote_ccy,
        is_inverse=False,
        price_precision=price_precision,
        price_increment=price_increment,
        size_precision=size_precision,
        size_increment=size_increment,
        max_quantity=Quantity.from_str("1000000.0000"),
        min_quantity=Quantity.from_str("0.0001"),
        max_notional=None,
        min_notional=Money(5.00, quote_ccy),
        max_price=Price.from_str(_decimal_str(100000000.0, price_precision)),
        min_price=Price.from_str(_decimal_str(price_increment_value, price_precision)),
        margin_init=Decimal("0.05"),
        margin_maint=Decimal("0.025"),
        maker_fee=Decimal(str(round(maker, 10))),
        taker_fee=Decimal(str(round(taker, 10))),
        ts_event=now_ns,
        ts_init=now_ns,
    )
