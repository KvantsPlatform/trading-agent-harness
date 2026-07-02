"""Formula / expression strategy engine — the in-house vectorized alpha engine.

This is the **formula representation** path, a sibling to the visual graph IR (it
does NOT touch the graph/Nautilus path). It is a generalization of
`cross_sectional.py`: that engine ranks a universe on ONE hardcoded factor slot
(`_score`); here that slot becomes an arbitrary **Alpha101-style expression**
evaluated over the OHLCV panel. The weights→returns pipeline downstream
(`signal → weights → (held.shift(1) * rets).sum()`, turnover cost, metrics, gate)
is reused unchanged so the leaderboard / dashboard / metric boxes work identically
to every other engine.

Decision: built in-house (NOT vectorbt — its license is incompatible with the
product's commercial use). Pure pandas/numpy, fully deterministic.

────────────────────────────────────────────────────────────────────────────────
FORMULA ENVELOPE (the schema — Phase 2/3 consume this; keep it MINIMAL & STABLE)
────────────────────────────────────────────────────────────────────────────────
A formula strategy is a single JSON object:

    {
      "representation": "formula",
      "expression": "<alpha expr>",          # e.g. "-rank(returns(close,5))"
      "config": {
        # universe — EXACTLY ONE of `symbols` or `universe` (a named snapshot):
        "symbols": ["BTC/USDT:USDT", "ETH/USDT:USDT", ...],   # explicit list
        "universe": "top_10_by_mcap",                          # OR a named universe
        "timeframe": "1d",                # bar size (default "1d")
        "exchange": "binance",            # OHLCV venue (default "binance")
        "rebalance_bars": 1,              # re-weight every N bars (default 1)
        "mode": "cross_sectional" | "single_asset",   # default cross_sectional
        "long_short": true,               # dollar-neutral L/S vs long-only (cs only)
        "market_neutral": true,           # demean weights to net-zero (cs only)
        "top_pct": 0.2                     # long top X / short bottom X (cs only; <=0 → use full demeaned book)
      }
    }

Notes on the envelope:
  * `representation` MUST equal "formula" — this is the routing discriminator.
  * `expression` is an alpha expression over the data names below.
  * `config.mode`:
      - "cross_sectional": the expression is ranked/normalized ACROSS symbols at
        each bar into dollar-neutral weights (mirrors cross_sectional.py).
      - "single_asset": time-series ops only; the score is signed/thresholded into
        a {-1,0,1} position on ONE symbol. Cross-sectional ops (rank/scale) are
        REJECTED by the validator in this mode.
  * For single_asset, give exactly one symbol (`symbols:["BTC/USDT:USDT"]`).

────────────────────────────────────────────────────────────────────────────────
OPERATORS (Alpha101 core) and PINNED SEMANTICS
────────────────────────────────────────────────────────────────────────────────
Data names (each a panel column == symbol, index == bar):
    open, high, low, close, volume, vwap, returns, funding
      - vwap     : typical price (high+low+close)/3 (no intraday ticks available)
      - returns  : close.pct_change() (1-bar simple return)
      - funding  : per-bar funding rate panel (carry); all-NaN if unavailable

Cross-sectional ops (operate ACROSS symbols at each bar, axis=1):
    rank(x)            -> pct rank across the cross-section, range [0,1].
                          PINNED: pandas rank(pct=True, axis=1), ties→average,
                          NaN→NaN (NaNs do not get a rank). Matches the engine's
                          existing rank/`_z` conventions (cross-sectional, NaN-safe).
    scale(x, a=1.0)    -> rescale each row so sum(|x|) == a (dollar normalization).

Time-series ops (operate DOWN time per symbol; look at past/current ONLY):
    delay(x, n)        -> x shifted forward n bars (x at t-n). n>=1, no look-ahead.
    delta(x, n)        -> x - delay(x, n).
    ts_mean(x, n)      -> trailing mean over n bars (rolling, min_periods=n).
    ts_std(x, n)       -> trailing std over n bars.
    ts_sum(x, n)       -> trailing sum over n bars.
    ts_rank(x, n)      -> trailing pct rank of x[t] within its own last-n window,
                          range [0,1]. PINNED: rolling rank, last value / window len.
    correlation(x,y,n) -> trailing Pearson correlation over n bars.
    covariance(x,y,n)  -> trailing covariance over n bars.
    decay_linear(x, n) -> linearly-weighted MA, weights n,n-1,...,1 normalized to 1
                          (most recent bar gets the LARGEST weight). No look-ahead.
    returns(x, n=1)    -> n-bar simple return: x / delay(x,n) - 1.
    zscore(x, n=None)  -> (x - mean) / std. If n given: TRAILING (time-series)
                          z-score over n bars (no look-ahead). If n omitted: in
                          single_asset → full-sample expanding-safe z (uses whole
                          column, acceptable for a static score); in cross_sectional
                          → row-wise (cross-sectional) z across symbols at each bar.

Elementwise / arithmetic (shape-preserving, no look-ahead):
    sign(x), abs(x), log(x)            (log of non-positive → NaN, never errors)
    x + y, x - y, x * y, x / y         (division by ~0 → NaN, never errors)
    -x, +x
    x > y, x < y, x >= y, x <= y       -> 1.0 / 0.0 mask
    x == y, x != y
    (cond) if-style via comparison * branch arithmetic; ternary not in the DSL.

Constants: integer/float literals (e.g. the `0.001` in Alpha101 #101).

All ops are NaN-tolerant (NaN propagates, never raises) and strictly causal:
no operator reads a future bar. This is the anti-lookahead guarantee, enforced
both here (only past/current indices used) and by the validator.
"""
from __future__ import annotations

import ast
import logging
from typing import Any

import numpy as np
import pandas as pd

from harness_core.engine.data_loader import load_ohlcv, parse_iso

logger = logging.getLogger(__name__)

# Round-trip-ish cost charged per unit of weight turnover at each rebalance —
# IDENTICAL to cross_sectional.py / carry.py so costs are consistent across engines.
COST_PER_TURNOVER = 0.0006

# The data names the expression may reference. Mirrored by the validator's
# DATA_NAMES whitelist (kept in sync — one source of truth is here).
DATA_NAMES = {"open", "high", "low", "close", "volume", "vwap", "returns", "funding"}

# Cross-sectional operators — illegal in single_asset mode (validator rejects them).
CROSS_SECTIONAL_OPS = {"rank", "scale"}


# ── Numba-accelerated kernels for the hot rolling ops (Req 7 Phase 4) ─────────
# `ts_rank` and `decay_linear` are the only rolling ops that fall back to
# pandas' Python-callback `.rolling().apply()` (≈330ms on a research-scale
# panel — the bottleneck for mining/Optuna sweeps).  The rest
# (ts_mean/ts_std/ts_sum/correlation/covariance) already use native pandas
# C-rolling and need no kernel.  These njit kernels compute the SAME PINNED
# values column-by-column in a tight nopython loop; they are guarded by an
# OPTIONAL import so the engine is numerically identical — and correct —
# whether or not numba is installed (the pandas path below stays the reference
# and the fallback).  Parity rule both honour: `min_periods=n` means a window
# yields a value only if ALL n observations are non-NaN, else NaN.
try:
    from numba import njit  # type: ignore

    _HAVE_NUMBA = True
except Exception:  # noqa: BLE001 — numba is an optional accelerator, never required
    _HAVE_NUMBA = False

    def njit(*args, **kwargs):  # type: ignore — no-op so the module imports without numba
        def _wrap(fn):
            return fn

        return _wrap


@njit(cache=True)
def _nb_ts_rank(a, n):  # a: 2-D (T, S) float64; returns (T, S) with [0,1] pct ranks
    T, S = a.shape
    out = np.full((T, S), np.nan)
    for j in range(S):
        for t in range(n - 1, T):
            last = a[t, j]
            below = 0
            ties = 0
            any_nan = False
            for k in range(t - n + 1, t + 1):
                v = a[k, j]
                if np.isnan(v):
                    any_nan = True
                    break
                if v < last:
                    below += 1
                elif v == last:
                    ties += 1
            if not any_nan:
                # full non-NaN window ⇒ cnt == n, ties counts `last` itself
                out[t, j] = (below + 0.5 * (ties - 1) + 0.5) / n
    return out


@njit(cache=True)
def _nb_decay_linear(a, w):  # a: 2-D (T, S); w: length-n weights (oldest→newest, as in the pandas dot)
    T, S = a.shape
    n = w.shape[0]
    out = np.full((T, S), np.nan)
    for j in range(S):
        for t in range(n - 1, T):
            acc = 0.0
            any_nan = False
            for k in range(n):
                v = a[t - n + 1 + k, j]
                if np.isnan(v):
                    any_nan = True
                    break
                acc += v * w[k]
            if not any_nan:
                out[t, j] = acc
    return out


# ════════════════════════════════════════════════════════════════════════════
# Operator library — each takes/returns a pandas DataFrame panel (index=bars,
# columns=symbols) OR a scalar. All are NaN-tolerant and strictly causal.
# ════════════════════════════════════════════════════════════════════════════
def _as_panel(x: Any) -> pd.DataFrame:
    if isinstance(x, pd.DataFrame):
        return x
    raise TypeError(f"expected a panel, got {type(x).__name__}")


def op_rank(x: pd.DataFrame) -> pd.DataFrame:
    """Cross-sectional pct rank across symbols at each bar. NaN→NaN, ties→average."""
    x = _as_panel(x)
    return x.rank(axis=1, pct=True, na_option="keep")


def op_scale(x: pd.DataFrame, a: float = 1.0) -> pd.DataFrame:
    """Rescale each row so sum(|x|) == a (dollar normalization, cross-sectional)."""
    x = _as_panel(x)
    denom = x.abs().sum(axis=1).replace(0.0, np.nan)
    return x.mul(a).div(denom, axis=0)


def op_delay(x: pd.DataFrame, n: int) -> pd.DataFrame:
    return _as_panel(x).shift(int(n))


def op_delta(x: pd.DataFrame, n: int) -> pd.DataFrame:
    x = _as_panel(x)
    return x - x.shift(int(n))


def op_ts_mean(x: pd.DataFrame, n: int) -> pd.DataFrame:
    n = int(n)
    return _as_panel(x).rolling(n, min_periods=n).mean()


def op_ts_std(x: pd.DataFrame, n: int) -> pd.DataFrame:
    n = int(n)
    return _as_panel(x).rolling(n, min_periods=n).std()


def op_ts_sum(x: pd.DataFrame, n: int) -> pd.DataFrame:
    n = int(n)
    return _as_panel(x).rolling(n, min_periods=n).sum()


def op_ts_rank(x: pd.DataFrame, n: int) -> pd.DataFrame:
    """Trailing pct rank of the last value within its own n-bar window, [0,1]."""
    x = _as_panel(x)
    n = int(n)

    if _HAVE_NUMBA and n >= 1 and len(x) >= n:
        arr = np.ascontiguousarray(x.to_numpy(dtype="float64"))
        res = _nb_ts_rank(arr, n)
        return pd.DataFrame(res, index=x.index, columns=x.columns)

    # Reference / fallback (pandas Python-callback). `min_periods=n` means apply
    # only fires on full non-NaN windows, so the in-callback NaN-filtering is
    # belt-and-suspenders — both paths yield NaN for any-NaN windows.
    def _last_rank(w: np.ndarray) -> float:
        last = w[-1]
        if np.isnan(last):
            return np.nan
        valid = w[~np.isnan(w)]
        if len(valid) <= 1:
            return np.nan
        # fraction of window strictly below + half of ties → average-rank pct in [0,1]
        below = np.sum(valid < last)
        ties = np.sum(valid == last)
        return (below + 0.5 * (ties - 1) + 0.5) / len(valid)

    return x.rolling(n, min_periods=n).apply(_last_rank, raw=True)


def op_correlation(x: pd.DataFrame, y: pd.DataFrame, n: int) -> pd.DataFrame:
    x, y = _as_panel(x), _as_panel(y)
    n = int(n)
    return x.rolling(n, min_periods=n).corr(y)


def op_covariance(x: pd.DataFrame, y: pd.DataFrame, n: int) -> pd.DataFrame:
    x, y = _as_panel(x), _as_panel(y)
    n = int(n)
    return x.rolling(n, min_periods=n).cov(y)


def op_decay_linear(x: pd.DataFrame, n: int) -> pd.DataFrame:
    """Linearly-weighted MA; weights n,n-1,...,1 normalized to sum 1 (recent=heaviest)."""
    x = _as_panel(x)
    n = int(n)
    w = np.arange(n, 0, -1, dtype=float)
    w = w / w.sum()

    if _HAVE_NUMBA and n >= 1 and len(x) >= n:
        arr = np.ascontiguousarray(x.to_numpy(dtype="float64"))
        res = _nb_decay_linear(arr, w)
        return pd.DataFrame(res, index=x.index, columns=x.columns)

    def _wmean(arr: np.ndarray) -> float:
        if np.any(np.isnan(arr)):
            return np.nan
        return float(np.dot(arr, w))

    return x.rolling(n, min_periods=n).apply(_wmean, raw=True)


def op_returns(x: pd.DataFrame, n: int = 1) -> pd.DataFrame:
    x = _as_panel(x)
    n = int(n)
    return x.pct_change(n)


def op_zscore(x: pd.DataFrame, n: int | None = None, *, cross_sectional: bool = True) -> pd.DataFrame:
    """z-score. n given → trailing time-series z over n bars (causal). n omitted →
    cross-sectional row-wise z (cs mode) or full-column z (single_asset mode)."""
    x = _as_panel(x)
    if n is not None:
        n = int(n)
        m = x.rolling(n, min_periods=n).mean()
        s = x.rolling(n, min_periods=n).std().replace(0.0, np.nan)
        return (x - m) / s
    if cross_sectional:
        m = x.mean(axis=1)
        s = x.std(axis=1).replace(0.0, np.nan)
        return x.sub(m, axis=0).div(s, axis=0)
    # single-asset, no window: standardize over the whole column (static score)
    m = x.mean(axis=0)
    s = x.std(axis=0).replace(0.0, np.nan)
    return (x - m) / s


def op_sign(x: pd.DataFrame) -> pd.DataFrame:
    return np.sign(_as_panel(x))


def op_abs(x: pd.DataFrame) -> pd.DataFrame:
    return _as_panel(x).abs()


def op_log(x: pd.DataFrame) -> pd.DataFrame:
    """log; non-positive → NaN (never raises)."""
    x = _as_panel(x)
    return np.log(x.where(x > 0))


# ════════════════════════════════════════════════════════════════════════════
# Expression evaluator — walks a validated AST against the panel namespace.
# ════════════════════════════════════════════════════════════════════════════
class FormulaEvalError(Exception):
    pass


def _safe_div(a: Any, b: Any) -> Any:
    """a / b with division by ~0 → NaN (never raises, never inf)."""
    if isinstance(b, pd.DataFrame):
        bb = b.replace(0.0, np.nan)
        return (a / bb) if not isinstance(a, pd.DataFrame) else a.div(bb)
    if isinstance(a, pd.DataFrame):
        if b == 0:
            return a * np.nan
        return a / b
    return (a / b) if b != 0 else np.nan


class _Evaluator:
    """Evaluates a whitelisted AST. `funcs` is the op table; `names` the data panels."""

    def __init__(self, names: dict[str, pd.DataFrame], *, cross_sectional: bool):
        self._names = names
        self._cs = cross_sectional
        self._funcs: dict[str, Any] = {
            "rank": op_rank,
            "scale": op_scale,
            "delay": op_delay,
            "delta": op_delta,
            "ts_mean": op_ts_mean,
            "ts_std": op_ts_std,
            "ts_sum": op_ts_sum,
            "ts_rank": op_ts_rank,
            "correlation": op_correlation,
            "covariance": op_covariance,
            "decay_linear": op_decay_linear,
            "returns": op_returns,
            "zscore": lambda x, n=None: op_zscore(x, n, cross_sectional=self._cs),
            "sign": op_sign,
            "abs": op_abs,
            "log": op_log,
        }

    def eval(self, expr: str) -> pd.DataFrame:
        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as e:
            raise FormulaEvalError(f"syntax error: {e}") from e
        return self._node(tree.body)

    def _node(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return float(node.value)
            raise FormulaEvalError(f"unsupported constant: {node.value!r}")
        if isinstance(node, ast.Name):
            if node.id not in self._names:
                raise FormulaEvalError(f"unknown data name: {node.id!r}")
            return self._names[node.id]
        if isinstance(node, ast.UnaryOp):
            v = self._node(node.operand)
            if isinstance(node.op, ast.USub):
                return -v
            if isinstance(node.op, ast.UAdd):
                return +v
            raise FormulaEvalError(f"unsupported unary op: {type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            a = self._node(node.left)
            b = self._node(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                return _safe_div(a, b)
            raise FormulaEvalError(f"unsupported binary op: {type(node.op).__name__}")
        if isinstance(node, ast.Compare):
            if len(node.ops) != 1 or len(node.comparators) != 1:
                raise FormulaEvalError("chained comparisons not supported")
            a = self._node(node.left)
            b = self._node(node.comparators[0])
            op = node.ops[0]
            if isinstance(op, ast.Gt):
                res = a > b
            elif isinstance(op, ast.Lt):
                res = a < b
            elif isinstance(op, ast.GtE):
                res = a >= b
            elif isinstance(op, ast.LtE):
                res = a <= b
            elif isinstance(op, ast.Eq):
                res = a == b
            elif isinstance(op, ast.NotEq):
                res = a != b
            else:
                raise FormulaEvalError(f"unsupported comparison: {type(op).__name__}")
            # boolean mask → {0.0,1.0} float panel
            return res.astype(float) if isinstance(res, pd.DataFrame) else float(bool(res))
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise FormulaEvalError("only direct function calls allowed")
            fname = node.func.id
            fn = self._funcs.get(fname)
            if fn is None:
                raise FormulaEvalError(f"unknown function: {fname!r}")
            if node.keywords:
                raise FormulaEvalError("keyword arguments not supported in formulas")
            args = [self._node(a) for a in node.args]
            try:
                return fn(*args)
            except FormulaEvalError:
                raise
            except Exception as e:  # noqa: BLE001
                raise FormulaEvalError(f"error evaluating {fname}: {e}") from e
        raise FormulaEvalError(f"unsupported expression node: {type(node).__name__}")


# ════════════════════════════════════════════════════════════════════════════
# Panel loading + universe resolution
# ════════════════════════════════════════════════════════════════════════════
def _resolve_symbols(config: dict[str, Any], end_dt) -> list[str]:
    syms = config.get("symbols")
    if syms:
        return [_to_perp(s) for s in syms]
    universe = config.get("universe")
    if universe:
        from harness_core.engine.universes.snapshots import KNOWN_UNIVERSES

        if universe not in KNOWN_UNIVERSES:
            raise FormulaEvalError(
                f"unknown universe {universe!r}; known: {sorted(KNOWN_UNIVERSES)}"
            )
        # use the latest snapshot at-or-before end_dt; drop stablecoins (no edge)
        snaps = KNOWN_UNIVERSES[universe]
        chosen = snaps[0]["assets"]
        for s in snaps:
            if parse_iso(s["date"] + "T00:00:00Z") <= end_dt:
                chosen = s["assets"]
        stable = {"USDT", "USDC", "BUSD", "DAI", "TUSD"}
        return [_to_perp(a) for a in chosen if a not in stable]
    raise FormulaEvalError("config must provide either `symbols` or `universe`")


def _to_perp(sym: str) -> str:
    """Normalize a bare base ('BTC') or 'BTC/USDT' to the perp form 'BTC/USDT:USDT'."""
    if ":" in sym:
        return sym
    if "/" in sym:
        return f"{sym}:{sym.split('/')[1]}"
    return f"{sym}/USDT:USDT"


def _build_panels(
    symbols: list[str], timeframe: str, exchange: str, start_dt, end_dt
) -> tuple[dict[str, pd.DataFrame], str]:
    """Load OHLCV (+funding) into a dict of aligned panels keyed by data name."""
    opens, highs, lows, closes, vols = {}, {}, {}, {}, {}
    data_source = "unknown"
    for s in symbols:
        try:
            df, src = load_ohlcv(s, timeframe, start_dt, end_dt, exchange=exchange)
        except Exception as e:  # noqa: BLE001
            logger.warning("formula: load failed %s: %s", s, e)
            continue
        if df is None or not len(df):
            continue
        opens[s] = df["open"].astype(float)
        highs[s] = df["high"].astype(float)
        lows[s] = df["low"].astype(float)
        closes[s] = df["close"].astype(float)
        vols[s] = df["volume"].astype(float)
        data_source = src
    if not closes:
        raise FormulaEvalError("no symbols had data")

    def _panel(d: dict[str, pd.Series]) -> pd.DataFrame:
        p = pd.DataFrame(d).sort_index()
        return p[~p.index.duplicated(keep="last")]

    close = _panel(closes)
    idx = close.index
    panels: dict[str, pd.DataFrame] = {
        "open": _panel(opens).reindex(idx),
        "high": _panel(highs).reindex(idx),
        "low": _panel(lows).reindex(idx),
        "close": close,
        "volume": _panel(vols).reindex(idx),
    }
    panels["vwap"] = (panels["high"] + panels["low"] + panels["close"]) / 3.0
    panels["returns"] = panels["close"].pct_change()

    # funding panel — only loaded if the expression references it (lazy, costly).
    panels["funding"] = _maybe_funding(symbols, exchange, start_dt, end_dt, idx)
    return panels, data_source


def _maybe_funding(symbols, exchange, start_dt, end_dt, idx) -> pd.DataFrame:
    """Per-bar funding panel aligned to `idx`. All-NaN if funding unavailable."""
    cols: dict[str, pd.Series] = {}
    try:
        from harness_core.data_service.ccxt_funding import get_funding_series

        for s in symbols:
            try:
                fs = get_funding_series(s, exchange, start_dt, end_dt)
            except Exception:  # noqa: BLE001
                fs = None
            if fs is not None and len(fs):
                daily = fs.resample("1D").sum() if fs.index.freq is None else fs
                cols[s] = daily
    except Exception as e:  # noqa: BLE001
        logger.info("formula: funding unavailable: %s", e)
    if not cols:
        return pd.DataFrame(np.nan, index=idx, columns=symbols)
    fp = pd.DataFrame(cols)
    if idx.tz is not None and fp.index.tz is None:
        fp.index = fp.index.tz_localize("UTC")
    elif idx.tz is None and fp.index.tz is not None:
        fp.index = fp.index.tz_localize(None)
    return fp.reindex(idx).reindex(columns=symbols)


# ════════════════════════════════════════════════════════════════════════════
# Score → positions, and the public entrypoint.
# ════════════════════════════════════════════════════════════════════════════
def _score_to_weights_cross_sectional(
    score: pd.DataFrame,
    *,
    rebalance_bars: int,
    long_short: bool,
    market_neutral: bool,
    top_pct: float,
    gross: float = 1.0,
) -> pd.DataFrame:
    """Turn the alpha panel into per-bar dollar weights (mirrors cross_sectional.py).

    If top_pct>0: long the top X fraction, short the bottom X (if long_short).
    Else: use the full demeaned/normalized book. Rebalances every N bars (weights
    forward-filled in between)."""
    cols = list(score.columns)
    held = pd.DataFrame(np.nan, index=score.index, columns=cols)
    n = len(score)
    for i in range(0, n, max(1, int(rebalance_bars))):
        row = score.iloc[i].dropna()
        if len(row) < 2:
            continue
        w = pd.Series(0.0, index=cols)
        if top_pct and top_pct > 0:
            k = max(1, int(round(len(row) * top_pct)))
            ranked = row.sort_values(ascending=False, kind="mergesort")
            longs = list(ranked.index[:k])
            shorts = list(ranked.index[-k:]) if long_short else []
            if shorts and set(longs) & set(shorts):
                # universe too small to separate — skip this rebalance
                continue
            if shorts:
                w[longs] = (gross / 2.0) / k
                w[shorts] = -(gross / 2.0) / k
            else:
                w[longs] = gross / k
        else:
            s = row.copy()
            if market_neutral or long_short:
                s = s - s.mean()  # demean → dollar-neutral
            denom = s.abs().sum()
            if denom <= 0:
                continue
            w_vals = s / denom * gross
            if not long_short:
                w_vals = w_vals.clip(lower=0.0)
                d2 = w_vals.abs().sum()
                if d2 <= 0:
                    continue
                w_vals = w_vals / d2 * gross
            w[w_vals.index] = w_vals
        held.iloc[i] = w.values
    return held.ffill().fillna(0.0)


def _score_to_position_single_asset(
    score: pd.DataFrame, *, rebalance_bars: int
) -> pd.DataFrame:
    """Sign the (single-column) score into a {-1,0,1} position, rebalanced every N bars."""
    pos = np.sign(score).fillna(0.0)
    rb = max(1, int(rebalance_bars))
    if rb > 1:
        mask = pd.Series(False, index=pos.index)
        mask.iloc[::rb] = True
        pos = pos.where(mask).ffill().fillna(0.0)
    return pos


def evaluate_formula(
    expression: str,
    config: dict[str, Any],
    *,
    start_date: str,
    end_date: str,
    initial_capital: float = 10_000.0,
):
    """Evaluate a formula strategy and return a BacktestResult.

    Mirrors cross_sectional.py's pipeline: build the score panel from the
    expression, turn it into weights/positions, run them through
    `signal → weights → (held.shift(1) * rets).sum()` with turnover cost, then
    `_compute_metrics` + `_validation_gate`."""
    from harness_core.engine.backtest import BacktestResult, _compute_metrics, _validation_gate

    cfg = dict(config or {})
    timeframe = cfg.get("timeframe", "1d")
    exchange = cfg.get("exchange", "binance")
    rebalance_bars = int(cfg.get("rebalance_bars", 1))
    mode = cfg.get("mode", "cross_sectional")
    long_short = bool(cfg.get("long_short", True))
    market_neutral = bool(cfg.get("market_neutral", True))
    top_pct = float(cfg.get("top_pct", 0.2))

    start_dt, end_dt = parse_iso(start_date), parse_iso(end_date)

    try:
        symbols = _resolve_symbols(cfg, end_dt)
        if mode == "single_asset" and len(symbols) != 1:
            return BacktestResult(
                status="error",
                error="single_asset mode requires exactly one symbol",
                error_code="INVALID_PARAMETER",
            )
        panels, data_source = _build_panels(symbols, timeframe, exchange, start_dt, end_dt)
    except FormulaEvalError as e:
        return BacktestResult(status="error", error=str(e), error_code="NO_DATA")

    # Evaluate the expression → score panel.
    evaluator = _Evaluator(panels, cross_sectional=(mode == "cross_sectional"))
    try:
        score = evaluator.eval(expression)
    except FormulaEvalError as e:
        return BacktestResult(status="error", error=f"formula error: {e}", error_code="FORMULA_ERROR")
    if not isinstance(score, pd.DataFrame):
        # scalar expression → no per-bar signal; broadcast across the panel
        score = pd.DataFrame(float(score), index=panels["close"].index, columns=panels["close"].columns)

    close = panels["close"]
    rets = close.pct_change()
    cols = list(close.columns)

    if mode == "single_asset":
        held = _score_to_position_single_asset(score, rebalance_bars=rebalance_bars)
    else:
        held = _score_to_weights_cross_sectional(
            score,
            rebalance_bars=rebalance_bars,
            long_short=long_short,
            market_neutral=market_neutral,
            top_pct=top_pct,
        )

    if held.abs().to_numpy().sum() == 0:
        return BacktestResult(status="error", error="formula produced no positions", error_code="NO_TRADES")

    # ── the reused weights→returns pipeline (yesterday's weights × today's return) ──
    port_ret = (held.shift(1) * rets).sum(axis=1)
    turnover = (held - held.shift(1)).abs().sum(axis=1)
    port_ret = (port_ret - turnover * COST_PER_TURNOVER).fillna(0.0)

    equity_vals = (1.0 + port_ret).cumprod() * initial_capital
    equity_curve: list[dict[str, Any]] = []
    peak = initial_capital
    for ts, eq in equity_vals.items():
        peak = max(peak, float(eq))
        dd = (peak - float(eq)) / peak * 100 if peak > 0 else 0.0
        equity_curve.append(
            {"timestamp": ts.isoformat(), "equity": round(float(eq), 2), "drawdown_pct": round(dd, 3)}
        )
    final_equity = float(equity_vals.iloc[-1])

    # ── trades: one leg per name per holding episode (a position change marks a leg) ──
    trades = _episodes_to_trades(held, close, cols, initial_capital)
    if not trades:
        return BacktestResult(status="error", error="no completed trades", error_code="NO_TRADES")

    metrics = _compute_metrics(initial_capital, final_equity, equity_curve, trades)
    metrics["data_source"] = data_source
    metrics["timeframe"] = timeframe
    metrics["universe_size"] = len(cols)
    metrics["mode"] = mode
    metrics["representation"] = "formula"
    metrics["total_slippage_cost_usd"] = round(
        float((turnover * COST_PER_TURNOVER).sum()) * initial_capital, 2
    )
    # benchmark = equal-weight buy-and-hold of the panel
    bench_ret = rets.mean(axis=1).fillna(0.0)
    bench_eq = (1.0 + bench_ret).cumprod()
    metrics["benchmark_return_pct"] = round((float(bench_eq.iloc[-1]) - 1.0) * 100, 3)
    metrics["alpha_pct"] = round(metrics["total_return_pct"] - metrics["benchmark_return_pct"], 3)

    validation = _validation_gate(trades, metrics)
    return BacktestResult(
        status="ok",
        metrics=metrics,
        equity_curve=equity_curve,
        trades=trades,
        validation_gate=validation,
        benchmark_curve=[
            {"timestamp": ts.isoformat(), "value": round(float(v), 4)} for ts, v in bench_eq.items()
        ],
    )


def _episodes_to_trades(
    held: pd.DataFrame, close: pd.DataFrame, cols: list[str], initial_capital: float
) -> list[dict[str, Any]]:
    """Turn the held-weight matrix into per-name holding-episode trades.

    A "trade" is a contiguous run of bars where a name's weight keeps the same
    sign; entry = first bar of the run, exit = the bar the sign changes/zeroes.
    Deterministic (column order, then time)."""
    trades: list[dict[str, Any]] = []
    idx = held.index
    for asset in cols:
        w = held[asset].to_numpy()
        prices = close[asset].to_numpy()
        n = len(w)
        k = 0
        while k < n:
            if w[k] == 0 or not np.isfinite(w[k]):
                k += 1
                continue
            sign0 = np.sign(w[k])
            j = k
            while j + 1 < n and np.sign(w[j + 1]) == sign0 and w[j + 1] != 0:
                j += 1
            p0, p1 = prices[k], prices[j]
            if np.isfinite(p0) and np.isfinite(p1) and p0 > 0:
                weight = float(w[k])
                leg_ret = weight * (p1 / p0 - 1.0)
                pnl = leg_ret * initial_capital - abs(weight) * COST_PER_TURNOVER * initial_capital
                trades.append({
                    "asset": asset,
                    "direction": "long" if weight > 0 else "short",
                    "entry_price": round(float(p0), 6),
                    "exit_price": round(float(p1), 6),
                    "quantity": round(abs(weight) * initial_capital / p0, 8),
                    "pnl": round(pnl, 4),
                    "pnl_pct": round(leg_ret * 100, 4),
                    "entry_time": idx[k].isoformat(),
                    "exit_time": idx[j].isoformat(),
                })
            k = j + 1
    # sort by entry time then asset for a stable, deterministic trade list
    trades.sort(key=lambda t: (t["entry_time"], t["asset"]))
    return trades
