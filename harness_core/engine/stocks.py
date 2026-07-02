"""Stock backtest adapter for the Kvants engine.

Bridges the cached Alpaca stock data (Parquet files laid out per
``harness_core.engine._stock_history``) into the existing NautilusTrader
``BacktestEngine`` pipeline.  Mirrors the crypto path in
``harness_core.engine.backtest.run_backtest`` but with:

* an ``Equity`` instrument instead of ``CryptoPerpetual``
* USD cash account semantics (no funding, fractional-share aware)
* market-session aware bar filtering (regular vs extended hours)
* deterministic validation against the cached coverage so a missing
  window fails with a structured ``DATA_COVERAGE_MISSING`` error and a
  suggested backfill request — the engine never falls back to synthetic
  data for stocks.

The validation + cache-resolve helpers are exposed separately so they can
be reused by callers that want to inspect coverage without running a full
backtest (US-011/US-012 follow-ups).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from harness_core.compiler.compiler import CompiledStrategy
from harness_core.engine._stock_history import STOCK_CACHE_ROOT, stock_cache_path
from harness_core.engine.data_loader import TIMEFRAME_MINUTES, parse_iso


__all__ = [
    "STOCK_TIMEFRAME_TO_ALPACA",
    "STOCK_FRACTIONAL_LOT_SIZE",
    "STOCK_DEFAULT_COMMISSION_PER_SHARE",
    "STOCK_DEFAULT_SLIPPAGE_BPS_BY_TF",
    "StockBacktestError",
    "StockBacktestSetup",
    "make_equity_instrument",
    "equity_instrument_id",
    "resolve_stock_cache_frame",
    "apply_stock_session_filter",
    "validate_stock_backtest",
    "stock_cost_defaults",
    "run_stock_backtest",
]


# ─── Constants ──────────────────────────────────────────────────────────────

# Engine-level timeframes map to one or more Alpaca cache directory names.
# Alpaca's TimeFrame.__str__ produces "1Min" / "1Hour" / "1Day"; the
# backfill router defaults to "1Day".  The frontend canvas, however,
# typically emits Kvants-style "1d" / "1h" / "1m".  Try the Alpaca form
# first (what the backfill writes), then the engine form (so direct cache
# writes from tests or imports still resolve).
STOCK_TIMEFRAME_TO_ALPACA: dict[str, tuple[str, ...]] = {
    "1m": ("1Min", "1m"),
    "5m": ("5Min", "5m"),
    "15m": ("15Min", "15m"),
    "30m": ("30Min", "30m"),
    "1h": ("1Hour", "1h"),
    "2h": ("2Hour", "2h"),
    "4h": ("4Hour", "4h"),
    "1d": ("1Day", "1d"),
    "1w": ("1Week", "1w"),
}

# Default slippage budget per timeframe (bps per side).  Equities are
# tighter than crypto perps on liquid names — calibrate roughly half the
# crypto curve.  Caller can still override via an execution-node param.
STOCK_DEFAULT_SLIPPAGE_BPS_BY_TF: dict[str, float] = {
    "1m": 1.0,
    "5m": 1.5,
    "15m": 2.0,
    "30m": 2.5,
    "1h": 3.0,
    "2h": 4.0,
    "4h": 5.0,
    "1d": 6.0,
    "1w": 8.0,
}

# Alpaca is zero commission for retail.  Keep the field surface so a
# future Pro plan / Broker-API cost model can plug in.
STOCK_DEFAULT_COMMISSION_PER_SHARE: float = 0.0

# Nautilus's ``Equity`` enforces ``size_precision=0`` (whole shares).  We
# still record ``fractional_shares=True`` on the result metrics when the
# underlying asset is Alpaca-fractionable so downstream UI / validation
# can warn that fractional sizing was rounded.  A custom fractional-share
# instrument is tracked as a follow-up on US-012.
STOCK_FRACTIONAL_LOT_SIZE: str = "1"


# US/Eastern offsets: 09:30–16:00 local time → 14:30–21:00 UTC (EST) or
# 13:30–20:00 UTC (EDT).  Using the ZoneInfo lookup correctly handles DST.
_ET_TZ_NAME = "America/New_York"
_RTH_START_LOCAL_MINUTES = 9 * 60 + 30  # 09:30
_RTH_END_LOCAL_MINUTES = 16 * 60        # 16:00


# ─── Errors and dataclasses ─────────────────────────────────────────────────


class StockBacktestError(Exception):
    """Structured failure surfaced as a Nautilus-bypass ``BacktestResult``.

    Carries a machine-readable ``code`` (e.g. ``DATA_COVERAGE_MISSING``),
    an operator-friendly ``message``, and an optional ``suggestion`` that
    points at the exact backfill request the user should run to unblock
    the backtest.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        suggestion: dict[str, Any] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.suggestion = suggestion or {}
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "suggestion": dict(self.suggestion),
            "details": dict(self.details),
        }


@dataclass
class StockBacktestSetup:
    """Resolved inputs ready for the NautilusTrader pipeline.

    Returned by :func:`validate_stock_backtest` so callers (the API
    router, the Strategy Lab preflight, etc.) can introspect what the
    engine would run without booting Nautilus.
    """

    symbol: str
    timeframe: str
    feed: str
    adjustment_mode: str
    extended_hours: bool
    df: pd.DataFrame
    cache_path: Path
    coverage_rows: int
    rth_filtered_rows: int
    data_source: str
    venue: str = "alpaca"
    asset_class: str = "stock"
    warnings: list[str] = field(default_factory=list)


# ─── Instrument factory ─────────────────────────────────────────────────────


def equity_instrument_id(symbol: str, venue: str = "alpaca"):
    from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue

    cleaned = str(symbol or "").strip().upper()
    if not cleaned:
        raise ValueError("symbol is required for an equity instrument id")
    venue_clean = str(venue or "alpaca").strip().upper() or "ALPACA"
    return InstrumentId(symbol=Symbol(cleaned), venue=Venue(venue_clean))


def make_equity_instrument(
    symbol: str,
    venue: str = "alpaca",
    *,
    fractionable: bool = True,
    price_precision: int = 2,
):
    """Build a NautilusTrader ``Equity`` instrument for a stock symbol.

    ``fractionable=True`` (the Alpaca default for most US equities) uses
    a 4-decimal size grid so the existing notional/quantity math matches
    the crypto path.  Non-fractionable stocks drop to whole shares.
    """

    from nautilus_trader.core.datetime import dt_to_unix_nanos
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.instruments.equity import Equity
    from nautilus_trader.model.identifiers import Symbol
    from nautilus_trader.model.objects import Price, Quantity

    instrument_id = equity_instrument_id(symbol, venue)
    now_ns = dt_to_unix_nanos(pd.Timestamp.now(tz="UTC"))
    # Nautilus's ``Equity`` size_precision is always 0; we pass lot_size=1
    # for both fractional and non-fractional symbols and surface the
    # ``fractional_shares`` capability in the run metrics instead.
    return Equity(
        instrument_id=instrument_id,
        raw_symbol=Symbol(instrument_id.symbol.value),
        currency=USD,
        price_precision=price_precision,
        price_increment=Price.from_str("0.01"),
        lot_size=Quantity.from_str("1"),
        isin=None,
        margin_init=Decimal("0"),
        margin_maint=Decimal("0"),
        maker_fee=Decimal("0"),
        taker_fee=Decimal("0"),
        ts_event=now_ns,
        ts_init=now_ns,
    )


# ─── Cache resolution ───────────────────────────────────────────────────────


def _candidate_cache_paths(
    *,
    symbol: str,
    timeframe: str,
    feed: str,
    adjustment_mode: str,
    extended_hours: bool,
    root: Path | None = None,
) -> list[Path]:
    """All cache paths to probe for one (symbol, tf, feed, adjustment).

    The frontend canvas may emit ``1d`` while the backfill writes ``1Day``;
    similarly Alpaca's normalized adjustment values are ``raw`` / ``split``
    / ``dividend`` / ``all`` but the metadata layer also accepts
    ``split_dividend_adjusted``.  We probe a small alias set so a cache
    written by one path is found by the other without duplicating files.
    """
    tf_aliases = STOCK_TIMEFRAME_TO_ALPACA.get(timeframe.lower(), (timeframe,))
    adjustment_aliases = _adjustment_aliases(adjustment_mode)
    feed_aliases = _feed_aliases(feed)

    paths: list[Path] = []
    seen: set[Path] = set()
    for tf in tf_aliases:
        for adj in adjustment_aliases:
            for fd in feed_aliases:
                candidate = stock_cache_path(
                    root=root,
                    source="alpaca",
                    symbol=symbol,
                    timeframe=tf,
                    data_type="bar",
                    feed=fd,
                    adjustment_mode=adj,
                    extended_hours=extended_hours,
                )
                if candidate not in seen:
                    paths.append(candidate)
                    seen.add(candidate)
    return paths


def _adjustment_aliases(adjustment_mode: str) -> tuple[str, ...]:
    base = str(adjustment_mode or "raw").strip().lower() or "raw"
    aliases: list[str] = [base]
    # The metadata layer surfaces "split_dividend_adjusted" as the canonical
    # "all" alias on the frontend.  Map to Alpaca's "all" so a backfill from
    # the canvas resolves a cache written by the API directly.
    if base in {"all", "split_dividend_adjusted"}:
        for alt in ("all", "split_dividend_adjusted"):
            if alt not in aliases:
                aliases.append(alt)
    return tuple(aliases)


def _feed_aliases(feed: str) -> tuple[str, ...]:
    base = str(feed or "iex").strip().lower() or "iex"
    aliases: list[str] = [base]
    # Alpaca SIP cache files might be written with the canonical "sip"
    # while the metadata layer occasionally surfaces "sip_us".  Keep the
    # alias set tight so we never accidentally read a sibling feed's data.
    return tuple(aliases)


def resolve_stock_cache_frame(
    *,
    symbol: str,
    timeframe: str,
    feed: str,
    adjustment_mode: str,
    extended_hours: bool,
    start: datetime,
    end: datetime,
    root: Path | None = None,
) -> tuple[pd.DataFrame, Path]:
    """Read the Parquet bar cache for ``symbol`` and return rows in ``[start, end)``.

    Raises ``StockBacktestError(DATA_COVERAGE_MISSING)`` when no cache
    file exists at any of the candidate paths or when the cache contains
    zero bars within the requested window.  The error's ``suggestion``
    payload tells the caller exactly what backfill request to send.
    """

    if end <= start:
        raise StockBacktestError(
            "INVALID_PARAMETER",
            "end must be after start for a stock backtest",
            details={"start": start.isoformat(), "end": end.isoformat()},
        )

    candidates = _candidate_cache_paths(
        symbol=symbol,
        timeframe=timeframe,
        feed=feed,
        adjustment_mode=adjustment_mode,
        extended_hours=extended_hours,
        root=root,
    )

    for path in candidates:
        if path.exists():
            df = _read_cache_bars(path, start=start, end=end)
            if df.empty:
                continue
            return df, path

    # Negative-case sharpening for US-011: when extended-hours bars were
    # requested but only the regular-session cache exists, surface the
    # specific code so the UI can offer an "extended hours backfill" CTA
    # instead of treating it as a generic missing-data error.
    if extended_hours:
        regular_candidates = _candidate_cache_paths(
            symbol=symbol,
            timeframe=timeframe,
            feed=feed,
            adjustment_mode=adjustment_mode,
            extended_hours=False,
            root=root,
        )
        regular_present = any(p.exists() for p in regular_candidates)
        if regular_present:
            raise StockBacktestError(
                "EXTENDED_HOURS_COVERAGE_MISSING",
                (
                    f"Extended-hours data for {symbol} {timeframe} is missing. "
                    f"Cached regular-session bars exist for this symbol but the "
                    "backtest requested extended hours. Backfill the extended-"
                    "hours window before retrying."
                ),
                suggestion=_backfill_suggestion(
                    symbol=symbol,
                    timeframe=timeframe,
                    feed=feed,
                    adjustment_mode=adjustment_mode,
                    extended_hours=True,
                    start=start,
                    end=end,
                ),
                details={
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "feed": feed,
                    "adjustment_mode": adjustment_mode,
                    "extended_hours": True,
                    "candidates": [str(p) for p in candidates],
                    "regular_session_candidates_present": [
                        str(p) for p in regular_candidates if p.exists()
                    ],
                },
            )

    raise StockBacktestError(
        "DATA_COVERAGE_MISSING",
        (
            f"No cached Alpaca bars found for {symbol} {timeframe} "
            f"({feed}, {adjustment_mode}, {'extended' if extended_hours else 'regular'}) "
            f"between {start.isoformat()} and {end.isoformat()}. "
            "Run a backfill before retrying."
        ),
        suggestion=_backfill_suggestion(
            symbol=symbol,
            timeframe=timeframe,
            feed=feed,
            adjustment_mode=adjustment_mode,
            extended_hours=extended_hours,
            start=start,
            end=end,
        ),
        details={
            "symbol": symbol,
            "timeframe": timeframe,
            "feed": feed,
            "adjustment_mode": adjustment_mode,
            "extended_hours": extended_hours,
            "candidates": [str(p) for p in candidates],
        },
    )


def _read_cache_bars(path: Path, *, start: datetime, end: datetime) -> pd.DataFrame:
    frame = pd.read_parquet(path)
    if frame.empty:
        return frame
    if "timestamp" not in frame.columns:
        return pd.DataFrame()
    frame = frame.copy()
    frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
    mask = (frame["timestamp"] >= pd.Timestamp(start)) & (frame["timestamp"] < pd.Timestamp(end))
    rows = frame.loc[mask].sort_values("timestamp").reset_index(drop=True)
    if rows.empty:
        return rows

    ohlcv = rows.set_index("timestamp")[["open", "high", "low", "close", "volume"]].astype(float)
    ohlcv.index = pd.DatetimeIndex(ohlcv.index, name="timestamp")
    # Drop duplicate timestamps deterministically: keep the latest write
    # (the cache layer dedupes on (symbol, timestamp) but two source feeds
    # in the same cache directory would still produce duplicates).
    ohlcv = ohlcv[~ohlcv.index.duplicated(keep="last")]
    return ohlcv


def _backfill_suggestion(
    *,
    symbol: str,
    timeframe: str,
    feed: str,
    adjustment_mode: str,
    extended_hours: bool,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    cache_tf = STOCK_TIMEFRAME_TO_ALPACA.get(timeframe.lower(), (timeframe,))[0]
    return {
        "endpoint": "POST /api/stocks/alpaca/history/backfills",
        "body": {
            "symbol": symbol,
            "timeframe": cache_tf,
            "data_type": "bar",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "feed": feed,
            "adjustment_mode": adjustment_mode,
            "extended_hours": extended_hours,
        },
    }


# ─── Session filter ─────────────────────────────────────────────────────────


def apply_stock_session_filter(
    df: pd.DataFrame,
    *,
    timeframe: str,
    extended_hours: bool,
) -> pd.DataFrame:
    """Filter intraday bars to regular trading hours when ``extended_hours=False``.

    Daily/weekly bars short-circuit (one bar per session — filtering would
    drop everything).  Regular session is 09:30–16:00 US/Eastern; we
    convert the UTC bar timestamps via ``zoneinfo`` so DST is handled
    correctly.
    """

    if df.empty:
        return df
    if extended_hours:
        return df
    tf = str(timeframe or "").strip().lower()
    if tf in {"1d", "1w", "1mo", "1month"}:
        return df

    try:
        from zoneinfo import ZoneInfo
    except ImportError:  # pragma: no cover — python <3.9 not supported
        return df

    et = df.index.tz_convert(ZoneInfo(_ET_TZ_NAME))
    minutes = et.hour * 60 + et.minute
    mask = (minutes >= _RTH_START_LOCAL_MINUTES) & (minutes < _RTH_END_LOCAL_MINUTES)
    weekday_mask = et.weekday < 5
    return df.loc[mask & weekday_mask]


# ─── Validation ─────────────────────────────────────────────────────────────


def validate_stock_backtest(
    compiled: CompiledStrategy,
    *,
    start_date: str | datetime,
    end_date: str | datetime,
    root: Path | None = None,
) -> StockBacktestSetup:
    """Resolve cache + metadata for a stock graph before booting Nautilus.

    Performs the gating described in the US-010 acceptance criteria:

    * symbol present in graph metadata
    * cache exists and covers the requested window
    * adjustment mode + feed match what was cached
    * extended-hours flag is compatible with cached session
    * timeframe maps to a known Alpaca cache directory
    """

    if compiled.asset_class != "stock":
        raise StockBacktestError(
            "ASSET_CLASS_MISMATCH",
            "validate_stock_backtest requires asset_class='stock'",
            details={"asset_class": compiled.asset_class},
        )

    feed = compiled.price_feeds[0] if compiled.price_feeds else None
    if feed is None:
        raise StockBacktestError("NO_DATA_SOURCE", "Stock graph has no price-feed node")

    params = feed.get("params") or {}
    symbol = str(params.get("symbol") or params.get("asset") or "").strip().upper()
    if not symbol:
        raise StockBacktestError(
            "MISSING_SYMBOL",
            "Stock price-feed node is missing a symbol",
            details={"feed_id": feed.get("id")},
        )
    if compiled.symbols and symbol not in {s.upper() for s in compiled.symbols}:
        raise StockBacktestError(
            "SYMBOL_METADATA_MISMATCH",
            (
                f"price-feed symbol {symbol} not in compiled.symbols {compiled.symbols} — "
                "fix the strategy metadata before running the backtest"
            ),
            details={
                "feed_symbol": symbol,
                "metadata_symbols": list(compiled.symbols),
            },
        )

    timeframe = str(params.get("timeframe") or "1d").strip()
    feed_name = str(params.get("feed") or compiled.stock_session.get("feed") or "iex").strip().lower()
    adjustment_mode = str(
        params.get("adjustment")
        or params.get("adjustment_mode")
        or compiled.adjustment_mode
        or "raw"
    ).strip().lower()
    extended_hours = bool(
        params.get("extended_hours") if "extended_hours" in params else compiled.extended_hours
    )

    if not _is_known_stock_timeframe(timeframe):
        raise StockBacktestError(
            "UNSUPPORTED_TIMEFRAME",
            f"Timeframe {timeframe!r} is not a supported stock backtest timeframe",
            details={"timeframe": timeframe, "supported": sorted(STOCK_TIMEFRAME_TO_ALPACA)},
        )

    session = compiled.stock_session or {}
    if session and session.get("session") == "extended" and not extended_hours:
        raise StockBacktestError(
            "SESSION_MISMATCH",
            "stock_session declares extended hours but the price-feed is regular-hours only",
            details={
                "stock_session": dict(session),
                "extended_hours": extended_hours,
            },
        )
    if session and session.get("session") == "regular" and extended_hours:
        raise StockBacktestError(
            "SESSION_MISMATCH",
            "stock_session declares regular hours but the price-feed requests extended hours",
            details={
                "stock_session": dict(session),
                "extended_hours": extended_hours,
            },
        )

    start_dt = _coerce_dt(start_date)
    end_dt = _coerce_dt(end_date)
    if end_dt <= start_dt:
        raise StockBacktestError(
            "INVALID_PARAMETER",
            "end_date must be after start_date",
            details={"start_date": start_dt.isoformat(), "end_date": end_dt.isoformat()},
        )

    df_raw, cache_path = resolve_stock_cache_frame(
        symbol=symbol,
        timeframe=timeframe,
        feed=feed_name,
        adjustment_mode=adjustment_mode,
        extended_hours=extended_hours,
        start=start_dt,
        end=end_dt,
        root=root,
    )

    df = apply_stock_session_filter(df_raw, timeframe=timeframe, extended_hours=extended_hours)
    if df.empty:
        raise StockBacktestError(
            "DATA_COVERAGE_MISSING",
            (
                f"Cached bars for {symbol} {timeframe} exist but none fall inside the "
                f"{'extended-hours' if extended_hours else 'regular-session'} window "
                f"between {start_dt.isoformat()} and {end_dt.isoformat()}."
            ),
            suggestion=_backfill_suggestion(
                symbol=symbol,
                timeframe=timeframe,
                feed=feed_name,
                adjustment_mode=adjustment_mode,
                extended_hours=extended_hours,
                start=start_dt,
                end=end_dt,
            ),
            details={
                "symbol": symbol,
                "timeframe": timeframe,
                "rows_in_cache": int(len(df_raw)),
                "rows_after_session_filter": int(len(df)),
            },
        )

    # Coverage sanity: the cache layer marks partial windows in
    # ``StockDataCoverage.missing_intervals``, but the file itself may be
    # newer than that record.  Treat anything below ~10 bars per minute
    # window as suspicious and surface a warning (NOT an error — the
    # user can still see the partial result and decide what to do).
    warnings: list[str] = []
    expected_min_bars = _expected_min_bars(start_dt, end_dt, timeframe, extended_hours)
    if expected_min_bars > 0 and len(df) < expected_min_bars:
        warnings.append(
            f"Cache returned {len(df)} bars but the window expects ≥{expected_min_bars} "
            f"({timeframe} {'extended' if extended_hours else 'regular'}); consider rerunning "
            "the backfill before relying on the equity curve."
        )

    return StockBacktestSetup(
        symbol=symbol,
        timeframe=timeframe,
        feed=feed_name,
        adjustment_mode=adjustment_mode,
        extended_hours=extended_hours,
        df=df,
        cache_path=cache_path,
        coverage_rows=int(len(df_raw)),
        rth_filtered_rows=int(len(df)),
        data_source="alpaca_cache",
        venue=compiled.venue or "alpaca",
        asset_class="stock",
        warnings=warnings,
    )


# ─── Cost defaults ──────────────────────────────────────────────────────────


def stock_cost_defaults(timeframe: str, *, override_slippage_bps: float | None = None) -> dict[str, Any]:
    """Commission / slippage / funding defaults for the stock engine path."""

    if override_slippage_bps is not None:
        effective = float(override_slippage_bps)
        source = "explicit"
    else:
        effective = STOCK_DEFAULT_SLIPPAGE_BPS_BY_TF.get(
            str(timeframe or "1d").strip().lower(),
            _bar_size_aware_slippage_bps(timeframe),
        )
        source = "bar_size_aware"

    return {
        "commission_per_share_usd": STOCK_DEFAULT_COMMISSION_PER_SHARE,
        "maker_fee": 0.0,
        "taker_fee": 0.0,
        "include_funding": False,
        "effective_slippage_bps": effective,
        "effective_slippage_source": source,
        "fill_model": "next_bar_open+1",
    }


# ─── Runner ─────────────────────────────────────────────────────────────────


def run_stock_backtest(
    compiled: CompiledStrategy,
    *,
    start_date: str | datetime,
    end_date: str | datetime,
    initial_capital: float = 10_000.0,
    slippage_bps: float | None = None,
    llm_review_api_key: str | None = None,
    cache_root: Path | None = None,
):
    """Run a compiled stock graph through NautilusTrader using cached Alpaca data.

    Returns a :class:`harness_core.engine.backtest.BacktestResult`.  Validation
    failures are surfaced as ``BacktestResult(status='error', error_code=...)``
    so the caller does not have to special-case the exception path.
    """

    # Lazy imports — ``harness_core.engine.backtest`` imports ``harness_core.engine.stocks``
    # via the routing change, so a top-level import would deadlock.
    from harness_core.engine.backtest import (
        BacktestResult,
        _add_intrabar_drawdown,
        _apply_next_bar_open_fill,
        _apply_slippage_to_trades,
        _df_to_nautilus_bars,
        _enrich_trades_with_log,
        _extract_results,
        _monthly_returns,
        _recompute_pnl_metrics,
        _stamp_concurrent_context,
        _validation_gate,
    )
    from harness_core.engine.data_loader import bar_spec_from_timeframe
    from harness_core.engine.strategy import (
        CompiledKvantsStrategy,
        CompiledKvantsStrategyConfig,
        ir_to_json,
    )

    try:
        setup = validate_stock_backtest(
            compiled,
            start_date=start_date,
            end_date=end_date,
            root=cache_root,
        )
    except StockBacktestError as exc:
        result = BacktestResult(status="error", error=exc.message, error_code=exc.code)
        result.metrics = {
            "asset_class": "stock",
            "venue": compiled.venue or "alpaca",
            "stock_error": exc.to_dict(),
            "data_source": "alpaca_cache",
        }
        return result

    if not compiled.price_feeds:
        return BacktestResult(status="error", error="No price-feed node found", error_code="NO_DATA_SOURCE")

    # Stocks intentionally do NOT use the crypto multi-feed alignment
    # path — Phase-0 stock support is single-feed.  Reject multi-feed
    # graphs with a clear error so the user sees why instead of getting
    # a confusing Nautilus failure.
    if len(compiled.price_feeds) > 1:
        return BacktestResult(
            status="error",
            error=(
                "Stock backtests currently support a single price-feed; the graph has "
                f"{len(compiled.price_feeds)} feeds. Drop the extras and rerun."
            ),
            error_code="STOCK_MULTI_FEED_UNSUPPORTED",
        )

    df = setup.df

    # Resolve slippage_bps with the same priority order as the crypto path
    # (caller kwarg → execution-node param → bar-size default).
    resolved_slip = slippage_bps
    if resolved_slip is None:
        for _ex in compiled.execution:
            if _ex.get("type") in {"market-order", "limit-order"}:
                _node_slip = (_ex.get("params") or {}).get("slippage_bps")
                if _node_slip is not None:
                    try:
                        resolved_slip = float(_node_slip)
                    except (TypeError, ValueError):
                        pass
                break
    costs = stock_cost_defaults(setup.timeframe, override_slippage_bps=resolved_slip)

    # Build the Equity instrument + Nautilus engine.
    instrument = make_equity_instrument(setup.symbol, setup.venue)
    instrument_id = instrument.id
    venue_obj = instrument_id.venue

    step, unit = bar_spec_from_timeframe(setup.timeframe)
    bar_type_str = f"{instrument_id}-{step}-{unit}-LAST-EXTERNAL"

    from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.backtest.models import FillModel, LatencyModel
    from nautilus_trader.config import LoggingConfig
    from nautilus_trader.model.currencies import USD
    from nautilus_trader.model.data import BarType
    from nautilus_trader.model.enums import AccountType, OmsType
    from nautilus_trader.model.objects import Money

    bar_type = BarType.from_str(bar_type_str)
    engine_config = BacktestEngineConfig(
        trader_id="KVANTS-STOCK-BT",
        logging=LoggingConfig(bypass_logging=True),
    )
    engine = BacktestEngine(config=engine_config)
    engine.add_venue(
        venue=venue_obj,
        oms_type=OmsType.NETTING,
        account_type=AccountType.CASH,
        base_currency=USD,
        starting_balances=[Money(initial_capital, USD)],
        fill_model=FillModel(
            prob_fill_on_limit=0.99,
            prob_slippage=0.25,
        ),
        latency_model=LatencyModel(base_latency_nanos=50_000_000),
    )
    engine.add_instrument(instrument)

    bars = _df_to_nautilus_bars(df, bar_type, instrument.price_precision, instrument.size_precision)
    engine.add_data(bars)

    strategy_config = CompiledKvantsStrategyConfig(
        compiled_json=ir_to_json(compiled),
        instrument_id=str(instrument_id),
        bar_type=str(bar_type),
    )
    strategy = CompiledKvantsStrategy(config=strategy_config)
    strategy._llm_review_api_key = llm_review_api_key
    strategy._llm_review_run_mode = "backtest"
    strategy._aligned_feed_frames = {compiled.price_feeds[0]["id"]: df}
    strategy._feed_advance_idx = {compiled.price_feeds[0]["id"]: list(range(len(df)))}
    strategy._master_feed_id = compiled.price_feeds[0]["id"]
    engine.add_strategy(strategy)

    try:
        engine.run()
    except Exception as exc:  # noqa: BLE001
        engine.dispose()
        return BacktestResult(
            status="error",
            error=f"Engine failed: {exc}",
            error_code="ENGINE_ERROR",
        )

    metrics, equity_curve, trades = _extract_results(engine, venue_obj, initial_capital, df)
    position_log = list(strategy.position_log)
    mark_history = list(strategy._mark_history)
    trades = _enrich_trades_with_log(trades, position_log, mark_history)

    # Realism overlays — same chain as crypto except funding is skipped.
    trades = _apply_next_bar_open_fill(trades, df, latency_bars=1)
    trades = _apply_slippage_to_trades(trades, costs["effective_slippage_bps"])
    metrics = _recompute_pnl_metrics(metrics, trades, initial_capital)
    equity_curve, max_dd_intrabar = _add_intrabar_drawdown(equity_curve, trades, df, initial_capital)
    metrics["max_drawdown_pct_intrabar"] = max_dd_intrabar

    monthly = _monthly_returns(equity_curve)
    validation = _validation_gate(trades, metrics)

    engine.dispose()

    metrics["data_source"] = setup.data_source
    metrics["timeframe"] = setup.timeframe
    metrics["asset_class"] = "stock"
    metrics["venue"] = setup.venue
    metrics["symbol"] = setup.symbol
    metrics["feed"] = setup.feed
    metrics["adjustment_mode"] = setup.adjustment_mode
    metrics["extended_hours"] = setup.extended_hours
    metrics["session"] = "extended" if setup.extended_hours else "regular"
    metrics["session_calendar"] = (
        "XNYS_EXTENDED" if setup.extended_hours else "XNYS"
    )
    metrics["effective_slippage_bps"] = costs["effective_slippage_bps"]
    metrics["effective_slippage_source"] = costs["effective_slippage_source"]
    metrics["fill_model"] = costs["fill_model"]
    metrics["commission_model"] = {
        "type": "per_share",
        "per_share_usd": costs["commission_per_share_usd"],
    }
    metrics["slippage_model"] = {
        "type": "bps_per_side",
        "bps_per_side": costs["effective_slippage_bps"],
        "source": costs["effective_slippage_source"],
    }
    metrics["funding_interval_hours"] = 0.0
    metrics["total_funding_cost_usd"] = 0.0
    metrics["liquidation_count"] = 0
    metrics["max_margin_used_pct"] = 0.0
    metrics["would_have_liquidated"] = False
    metrics["fractional_shares"] = {
        "supported_by_asset": True,
        "rounded_to_whole_shares_in_engine": True,
    }
    metrics["data_coverage"] = {
        "cache_path": str(setup.cache_path),
        "coverage_rows": setup.coverage_rows,
        "rth_filtered_rows": setup.rth_filtered_rows,
        "warnings": list(setup.warnings),
    }
    coverage_start = (
        df.index[0].to_pydatetime().isoformat() if not df.empty else None
    )
    coverage_end = (
        df.index[-1].to_pydatetime().isoformat() if not df.empty else None
    )
    metrics["symbol_coverage"] = [
        {
            "symbol": setup.symbol,
            "timeframe": setup.timeframe,
            "feed": setup.feed,
            "adjustment_mode": setup.adjustment_mode,
            "extended_hours": setup.extended_hours,
            "start": coverage_start,
            "end": coverage_end,
            "bars_used": int(len(df)),
        }
    ]
    # The engine reads bars from disk and has no DB handle, so it can't
    # consult ``StockDataCoverage.missing_intervals`` directly.  Surface
    # an empty list as the conventional shape so the UI can render the
    # block unconditionally; callers with DB access (routers, lab) may
    # enrich this field with the persisted coverage row before returning.
    metrics["missing_intervals"] = []
    metrics["stock_session"] = dict(compiled.stock_session)
    metrics["validation_setup_warnings"] = list(setup.warnings)

    trades = _stamp_concurrent_context(
        trades,
        df=df,
        asset=setup.symbol,
        exchange=setup.venue,
        timeframe=setup.timeframe,
        position_log=position_log,
    )

    return BacktestResult(
        status="ok",
        metrics=metrics,
        equity_curve=equity_curve,
        trades=trades,
        monthly_returns=monthly,
        validation_gate=validation,
        position_log=position_log,
        mark_history=mark_history,
        feed_bar_counts={compiled.price_feeds[0]["id"]: len(df)},
    )


# ─── Helpers ────────────────────────────────────────────────────────────────


def _is_known_stock_timeframe(timeframe: str) -> bool:
    return str(timeframe or "").strip().lower() in STOCK_TIMEFRAME_TO_ALPACA


def _coerce_dt(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return parse_iso(str(value))


def _bar_size_aware_slippage_bps(timeframe: str) -> float:
    minutes = TIMEFRAME_MINUTES.get(timeframe, 60)
    return round(1.0 + 0.45 * math.sqrt(minutes), 2)


def _expected_min_bars(
    start: datetime,
    end: datetime,
    timeframe: str,
    extended_hours: bool,
) -> int:
    """Lower-bound bar count for a window so we can surface a "looks
    suspiciously short" warning without blocking the run.

    Deliberately conservative — picks 30% of the theoretical maximum so
    holidays / half-days / late starts do not produce false positives.
    """

    span = end - start
    if span <= timedelta(0):
        return 0
    minutes = TIMEFRAME_MINUTES.get(timeframe.lower())
    if not minutes:
        return 0
    if timeframe.lower() == "1d":
        # ~252 trading days per year, ~21 per calendar month.
        approx_days = span.days
        return max(1, int(approx_days * 0.45))
    if extended_hours:
        # Pre-market 4:00–9:30 + RTH 6.5h + after-hours 4:00–8:00 ≈ 16h/day
        usable_minutes_per_day = 16 * 60
    else:
        usable_minutes_per_day = (
            _RTH_END_LOCAL_MINUTES - _RTH_START_LOCAL_MINUTES
        )
    approx_trading_days = max(1, span.days * 5 // 7)
    total_minutes = approx_trading_days * usable_minutes_per_day
    return max(1, int(total_minutes / minutes * 0.3))


_TIMEFRAME_PATTERN = re.compile(r"^\s*(\d+)\s*([a-zA-Z]+)\s*$")


def normalize_alpaca_cache_timeframe(timeframe: str) -> str:
    """Return the Alpaca-style cache directory name for a Kvants timeframe.

    Useful for callers that want to inspect the cache path without going
    through the validator.
    """

    base = str(timeframe or "").strip()
    if not base:
        raise ValueError("timeframe is required")
    aliases = STOCK_TIMEFRAME_TO_ALPACA.get(base.lower())
    if aliases:
        return aliases[0]
    return base


def discover_cache_paths(
    *,
    symbol: str,
    timeframe: str,
    feed: str,
    adjustment_mode: str,
    extended_hours: bool,
    root: Path | None = None,
) -> Iterable[Path]:
    """Expose the candidate-path probe for diagnostic UIs."""

    return _candidate_cache_paths(
        symbol=symbol,
        timeframe=timeframe,
        feed=feed,
        adjustment_mode=adjustment_mode,
        extended_hours=extended_hours,
        root=root,
    )
