"""Signal Logger — DuckDB ledger for triggers + forward returns.

Two ingestion paths:
  1. `ingest_from_backtest()` — extract triggers from a freshly-run backtest
     (uses entry events as triggers, computes forward returns from the bar series).
     This is the *immediate* path that lets users get a Gate 0 verdict without
     needing live exchange WS.
  2. `log_live_trigger()` — called by a future live runner subscribing to
     real-time market data. Same schema, same analyzer.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from harness_core.config import DATA_DIR

LOGGER_DB = DATA_DIR / "signal_logger.duckdb"

HORIZON_BARS_4H = {"1m": 1, "5m": 1, "15m": 1, "1h": 1, "4h": 1, "24h": 6}
HORIZON_BARS_1H = {"1m": 1, "5m": 1, "15m": 1, "1h": 1, "4h": 4, "24h": 24}
HORIZON_BARS_1D = {"1m": 0, "5m": 0, "15m": 0, "1h": 0, "4h": 0, "24h": 1}


def _connect() -> duckdb.DuckDBPyConnection:
    LOGGER_DB.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(LOGGER_DB))


def init_db() -> None:
    con = _connect()
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS signal_triggers (
            trigger_id          VARCHAR PRIMARY KEY,
            strategy_id         INTEGER NOT NULL,
            timestamp_utc       TIMESTAMP NOT NULL,
            instrument          VARCHAR NOT NULL,
            exchange            VARCHAR NOT NULL,
            signal_direction    VARCHAR NOT NULL,
            signal_value        DOUBLE,
            signal_strength     DOUBLE,
            regime_label        VARCHAR,
            mid_price           DOUBLE,
            bid_price           DOUBLE,
            ask_price           DOUBLE,
            spread_bps          DOUBLE,
            book_imbalance      DOUBLE,
            volume_1min         DOUBLE,
            rsi_value           DOUBLE,
            macd_value          DOUBLE,
            atr_value           DOUBLE,
            supertrend_dir      INTEGER,
            funding_rate        DOUBLE,
            funding_z_score     DOUBLE,
            bb_width            DOUBLE,
            volume_ratio        DOUBLE,
            fwd_1m_bps          DOUBLE,
            fwd_5m_bps          DOUBLE,
            fwd_15m_bps         DOUBLE,
            fwd_1h_bps          DOUBLE,
            fwd_4h_bps          DOUBLE,
            fwd_24h_bps         DOUBLE,
            source              VARCHAR DEFAULT 'backtest',
            created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    con.close()


def trigger_count(strategy_id: int) -> int:
    con = _connect()
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM signal_triggers WHERE strategy_id = ?", [strategy_id]
        ).fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def load_triggers(strategy_id: int) -> pd.DataFrame:
    init_db()
    con = _connect()
    try:
        df = con.execute(
            "SELECT * FROM signal_triggers WHERE strategy_id = ? ORDER BY timestamp_utc",
            [strategy_id],
        ).df()
        return df
    finally:
        con.close()


def clear_triggers(strategy_id: int) -> int:
    init_db()
    con = _connect()
    try:
        n = trigger_count(strategy_id)
        con.execute("DELETE FROM signal_triggers WHERE strategy_id = ?", [strategy_id])
        return n
    finally:
        con.close()


def ingest_from_backtest(
    strategy_id: int,
    *,
    position_log: list[dict],
    bar_df: pd.DataFrame,
    asset: str,
    exchange: str,
    timeframe: str,
) -> int:
    """Translate a backtest's position log into trigger rows with forward returns.

    Each `entry_signal` event in the position log becomes a trigger. We then
    look up forward returns from the bar series at the 6 horizons. Returns
    the number of triggers ingested.
    """
    init_db()
    if bar_df is None or bar_df.empty:
        return 0
    if not isinstance(bar_df.index, pd.DatetimeIndex):
        return 0

    horizon_bars = _horizon_bars_for_timeframe(timeframe)
    closes = bar_df["close"].astype(float)

    rows: list[dict] = []
    for ev in position_log:
        if ev.get("event") != "entry_signal":
            continue
        ts_iso = ev.get("timestamp")
        if not ts_iso:
            continue
        try:
            ts = pd.Timestamp(ts_iso)
            if ts.tzinfo is None:
                ts = ts.tz_localize("UTC")
        except Exception:
            continue
        idx_pos = bar_df.index.searchsorted(ts)
        if idx_pos >= len(bar_df):
            continue

        entry_price = float(ev.get("price") or closes.iloc[idx_pos])
        direction_raw = (ev.get("detail") or "").upper()
        direction = "LONG" if "LONG" in direction_raw else ("SHORT" if "SHORT" in direction_raw else "LONG")
        sign = 1.0 if direction == "LONG" else -1.0

        # Build the trigger row
        trig: dict = {
            "trigger_id": str(uuid.uuid4()),
            "strategy_id": int(strategy_id),
            "timestamp_utc": ts.to_pydatetime().replace(tzinfo=None),
            "instrument": asset,
            "exchange": exchange,
            "signal_direction": direction,
            "signal_value": float(ev.get("price") or 0.0),
            "signal_strength": float(ev.get("quantity", 0.0)) if ev.get("quantity") else 0.5,
            "regime_label": _infer_regime(bar_df.iloc[max(0, idx_pos - 60):idx_pos + 1]),
            "mid_price": entry_price,
            "bid_price": entry_price * 0.9999,
            "ask_price": entry_price * 1.0001,
            "spread_bps": 1.0,
            "book_imbalance": 0.0,
            "volume_1min": float(bar_df["volume"].iloc[idx_pos]) if "volume" in bar_df.columns else 0.0,
            "source": "backtest",
        }

        # Forward returns at each horizon
        for h, n_bars in horizon_bars.items():
            if n_bars <= 0:
                continue
            fwd_idx = idx_pos + n_bars
            if fwd_idx >= len(closes):
                continue
            fwd_price = float(closes.iloc[fwd_idx])
            raw_bps = (fwd_price - entry_price) / entry_price * 10_000
            trig[f"fwd_{h}_bps"] = round(raw_bps * sign, 4)

        rows.append(trig)

    if not rows:
        return 0

    df = pd.DataFrame(rows)
    cols = [
        "trigger_id", "strategy_id", "timestamp_utc", "instrument", "exchange",
        "signal_direction", "signal_value", "signal_strength", "regime_label",
        "mid_price", "bid_price", "ask_price", "spread_bps", "book_imbalance", "volume_1min",
        "rsi_value", "macd_value", "atr_value", "supertrend_dir", "funding_rate",
        "funding_z_score", "bb_width", "volume_ratio",
        "fwd_1m_bps", "fwd_5m_bps", "fwd_15m_bps", "fwd_1h_bps", "fwd_4h_bps", "fwd_24h_bps",
        "source",
    ]
    for c in cols:
        if c not in df.columns:
            df[c] = None
    df = df[cols]

    con = _connect()
    try:
        con.register("rows_df", df)
        con.execute("INSERT INTO signal_triggers SELECT *, CURRENT_TIMESTAMP FROM rows_df")
        return len(df)
    finally:
        con.close()


def _horizon_bars_for_timeframe(timeframe: str) -> dict[str, int]:
    """Return {horizon: number_of_bars} mapping for the given chart timeframe."""
    tf_to_minutes = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
    minutes_per_bar = tf_to_minutes.get(timeframe, 240)
    horizon_minutes = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "24h": 1440}
    return {h: max(1, round(m / minutes_per_bar)) for h, m in horizon_minutes.items()}


def _infer_regime(window: pd.DataFrame) -> str:
    if len(window) < 10:
        return "unknown"
    closes = window["close"].astype(float).values
    if len(closes) < 5:
        return "unknown"
    log_ret = np.diff(np.log(closes))
    vol = float(np.std(log_ret) * np.sqrt(252 * 6))  # rough annualised
    ret = float((closes[-1] / closes[0]) - 1)
    if vol > 1.5:
        return "crisis"
    if vol > 0.6 and abs(ret) < 0.02:
        return "high_vol_meanrev"
    if ret > 0.02:
        return "bull_trending"
    if ret < -0.02:
        return "bear_trending"
    return "low_vol_range"
