from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from harness_core.config import DATA_DIR

BRAINS_DIR = DATA_DIR / "brains"
BRAINS_DIR.mkdir(parents=True, exist_ok=True)


TRADES_SCHEMA = {
    "trade_id": "int64",
    "strategy_id": "int64",
    "mode": "string",
    # `graph_hash` — 16-char fingerprint of the strategy graph at the time
    # this trade was ingested. Lets us replace prior backtest rows when
    # the user re-runs the same (or modified) graph instead of accumulating
    # duplicates. Live-mode rows carry the hash at fill time but are never
    # replaced — they're real exchange fills. Defaults to "" for backward-
    # compat with pre-fix parquet files that don't have the column.
    "graph_hash": "string",
    "deployment_id": "string",
    "execution_id": "string",
    "asset": "string",
    "exchange": "string",
    "timeframe": "string",
    "direction": "string",
    "entry_time": "datetime64[ns, UTC]",
    "exit_time": "datetime64[ns, UTC]",
    "entry_price": "float64",
    "exit_price": "float64",
    "quantity": "float64",
    "leverage": "int64",
    "pnl_usd": "float64",
    "pnl_pct": "float64",
    "fees_usd": "float64",
    "funding_usd": "float64",
    "bars_held": "int64",
    "exit_reason": "string",
    "regime_at_entry": "string",
    "vol_at_entry": "float64",
    "atr_at_entry": "float64",
    "trend_strength_at_entry": "float64",
    "drawdown_at_entry": "float64",
    "equity_at_entry": "float64",
    "equity_at_exit": "float64",
    "mfe_pct": "float64",
    "mae_pct": "float64",
    "conviction": "float64",
    "btc_return_during_trade": "float64",
    "btc_corr_window": "float64",
    "factor_btc_beta": "float64",
    "factor_momentum_beta": "float64",
    "factor_meanrev_beta": "float64",
    "factor_residual_alpha": "float64",
}


def strategy_dir(strategy_id: int) -> Path:
    p = BRAINS_DIR / str(strategy_id)
    p.mkdir(parents=True, exist_ok=True)
    return p


def trades_path(strategy_id: int) -> Path:
    return strategy_dir(strategy_id) / "trades.parquet"


def brain_json_path(strategy_id: int) -> Path:
    return strategy_dir(strategy_id) / "brain.json"


def snapshots_path(strategy_id: int) -> Path:
    return strategy_dir(strategy_id) / "snapshots.parquet"


def empty_trades_df() -> pd.DataFrame:
    df = pd.DataFrame({col: pd.Series(dtype=dt) for col, dt in TRADES_SCHEMA.items()})
    return df


def load_trades(strategy_id: int) -> pd.DataFrame:
    path = trades_path(strategy_id)
    if not path.exists():
        return empty_trades_df()
    try:
        df = pd.read_parquet(path)
    except Exception:
        return empty_trades_df()
    for col in TRADES_SCHEMA:
        if col not in df.columns:
            df[col] = pd.Series(dtype=TRADES_SCHEMA[col])
    return df


def save_trades(strategy_id: int, df: pd.DataFrame) -> None:
    path = trades_path(strategy_id)
    df.to_parquet(path, index=False)


def append_trades(strategy_id: int, new_rows: list[dict[str, Any]]) -> int:
    """Append trade rows. Used for LIVE fills — never replaces existing.

    For backtest ingestion the right entry point is
    `replace_backtest_run`, which prevents duplicate accumulation when
    the same backtest is re-run. Keeping append_trades for the live
    path (each fill is a unique event that should accumulate).
    """
    if not new_rows:
        return 0
    existing = load_trades(strategy_id)
    next_id = (existing["trade_id"].max() + 1) if len(existing) else 1
    if pd.isna(next_id):
        next_id = 1
    next_id = int(next_id)

    rows = []
    for i, r in enumerate(new_rows):
        row = {col: r.get(col, _default_for(col)) for col in TRADES_SCHEMA}
        row["trade_id"] = next_id + i
        row["strategy_id"] = int(r.get("strategy_id", 0))
        rows.append(row)

    new_df = pd.DataFrame(rows)
    for col, dt in TRADES_SCHEMA.items():
        if col in new_df.columns:
            try:
                if dt.startswith("datetime"):
                    new_df[col] = pd.to_datetime(new_df[col], utc=True, errors="coerce")
                elif dt == "string":
                    new_df[col] = new_df[col].astype("string")
                else:
                    new_df[col] = new_df[col].astype(dt, errors="ignore")
            except Exception:
                pass

    combined = pd.concat([existing, new_df], ignore_index=True)
    save_trades(strategy_id, combined)
    return len(new_rows)


def live_trade_exists(
    strategy_id: int,
    *,
    execution_id: str,
    deployment_id: str | None = None,
) -> bool:
    if not execution_id:
        return False

    existing = load_trades(strategy_id)
    if len(existing) == 0:
        return False

    if "mode" not in existing.columns or "execution_id" not in existing.columns:
        return False

    mode_col = existing["mode"].astype("string").fillna("")
    execution_col = existing["execution_id"].astype("string").fillna("")
    deployment_col = (
        existing["deployment_id"].astype("string").fillna("")
        if "deployment_id" in existing.columns
        else pd.Series([""] * len(existing), index=existing.index, dtype="string")
    )

    mask = (
        (mode_col == "live")
        & (execution_col == str(execution_id))
        & (deployment_col == str(deployment_id or ""))
    )
    return bool(mask.any())


def replace_backtest_run(
    strategy_id: int,
    *,
    graph_hash: str,
    new_rows: list[dict[str, Any]],
) -> tuple[int, int]:
    """Replace all backtest-mode trades with `graph_hash` by the new set.

    Solves finding #2 in the E2E sync audit: previously every
    `feed_brain=true` backtest call appended a full new set of trades,
    accumulating duplicates. The brain analytics over-fit to phantom
    rows.

    Live-mode rows (`mode != "backtest"`) and rows with a DIFFERENT
    `graph_hash` are preserved — those are either real exchange fills or
    results from a prior graph version the user may want for comparison.

    Returns (rows_removed, rows_added).
    """
    if not graph_hash:
        # Defensive: empty hash falls back to append-only. We don't want
        # to silently wipe trade history if the caller forgot to pass
        # the hash.
        return 0, append_trades(strategy_id, new_rows)

    existing = load_trades(strategy_id)
    rows_removed = 0
    if len(existing):
        # Match BACKTEST rows with the same hash. Tolerate older parquet
        # files that don't have the graph_hash column.
        mode_col = existing["mode"].astype("string") if "mode" in existing.columns else None
        hash_col = (
            existing["graph_hash"].astype("string")
            if "graph_hash" in existing.columns
            else None
        )
        if mode_col is not None and hash_col is not None:
            mask = (mode_col == "backtest") & (hash_col == graph_hash)
            rows_removed = int(mask.sum())
            existing = existing[~mask].reset_index(drop=True)
            save_trades(strategy_id, existing)

    # Tag every new row with the hash before append.
    tagged_rows = [{**r, "graph_hash": graph_hash} for r in new_rows]
    rows_added = append_trades(strategy_id, tagged_rows)
    return rows_removed, rows_added


def _default_for(col: str) -> Any:
    dt = TRADES_SCHEMA[col]
    if dt.startswith("int"):
        return 0
    if dt.startswith("float"):
        return 0.0
    if dt.startswith("datetime"):
        return pd.NaT
    return ""


def load_brain_json(strategy_id: int) -> dict[str, Any]:
    p = brain_json_path(strategy_id)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def save_brain_json(strategy_id: int, data: dict[str, Any]) -> None:
    p = brain_json_path(strategy_id)
    payload = dict(data)
    payload["last_updated"] = datetime.now(timezone.utc).isoformat()
    p.write_text(json.dumps(payload, indent=2, default=str))


def append_snapshot(strategy_id: int, snapshot: dict[str, Any]) -> None:
    """Append a Mirror snapshot — used for behavioural-signature trend analysis."""
    p = snapshots_path(strategy_id)
    row = {
        "timestamp": pd.Timestamp.now(tz="UTC"),
        **snapshot,
    }
    df = pd.DataFrame([row])
    if p.exists():
        try:
            existing = pd.read_parquet(p)
            df = pd.concat([existing, df], ignore_index=True)
        except Exception:
            pass
    df.to_parquet(p, index=False)


def load_snapshots(strategy_id: int) -> pd.DataFrame:
    p = snapshots_path(strategy_id)
    if not p.exists():
        return pd.DataFrame()
    try:
        return pd.read_parquet(p)
    except Exception:
        return pd.DataFrame()
