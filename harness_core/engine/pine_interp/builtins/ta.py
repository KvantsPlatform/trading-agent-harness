"""Pine `ta.*` indicator dispatch.

This module is a v1 shortcut. Each `ta.*` indicator is registered as a
`_PerBarFn` wrapper. The wrapper exposes `_call_per_bar(ctx, series_name, period)`
which:
  1. Looks up `ctx.history[series_name]` (the SeriesHistory ring buffer).
  2. Pulls the last `period` values into a numpy array.
  3. Hands them to a pure-numpy implementation (or talib if available).
  4. Returns the most recent indicator value as a float.

The "real" dispatch in lowering will eventually route `ta.sma(close, 14)` by
detecting `ta.*` calls and inlining a per-bar history lookup based on the
symbolic series name passed as the first arg. That refactor is Task 11.5 and
is gated on Phase 4 parser-statements landing.

For now, direct tests call `_call_per_bar` to validate the indicator math.
"""
from __future__ import annotations

import numpy as np

try:
    import talib  # type: ignore
    HAS_TALIB = True
except ImportError:
    HAS_TALIB = False

from harness_core.engine.pine_interp.dispatch import register
from harness_core.engine.pine_interp.values import NA, is_na


class _PerBarFn:
    """Wraps a function that takes (ctx, series_name, period) and returns the value at the current bar.

    Pine's `ta.sma(close, 14)` returns one scalar per bar.  We rebuild a window from history
    on demand, run the indicator over the window, return the last value.

    `window_extra` widens the slice for indicators that need more than `period` raw samples
    (e.g. RSI needs `period+1` closes to produce `period` deltas).
    """

    def __init__(self, name: str, np_fn, window_extra=0):
        """`window_extra` may be an int or a callable `period -> int`."""
        self.name = name
        self.np_fn = np_fn
        self.window_extra = window_extra

    def __call__(self, source, period):
        # The dispatch path passes already-resolved values, but for ta.* the "source" arg
        # has to be re-routed to operate on the source's *history*, not just the current bar.
        # We bind the per-bar lookup at lower-time and capture ctx + series name. Indirect.
        raise NotImplementedError(
            "call _call_per_bar with (ctx, series_name, period) instead"
        )

    def _resolve_extra(self, period: int) -> int:
        if callable(self.window_extra):
            return self.window_extra(period)
        return self.window_extra

    def _call_per_bar(self, ctx, series_name: str, period: int) -> float:
        history = ctx.history.get(series_name)
        window = period + self._resolve_extra(period)
        if history is None or len(history) < window:
            return NA
        # Pull the last `window` values from the ring buffer
        vals = np.array([history.get(i) for i in range(window)][::-1])
        if np.any([is_na(v) for v in vals]):
            return NA
        result = self.np_fn(vals.astype(np.float64), period)
        if is_na(result):
            return NA
        return float(result)


# ---------------------------------------------------------------------------
# Task 11.1 — core indicators: SMA, EMA, RSI
# ---------------------------------------------------------------------------

def _sma(values: np.ndarray, period: int) -> float:
    return values[-period:].mean()


def _ema(values: np.ndarray, period: int) -> float:
    if HAS_TALIB:
        return talib.EMA(values, timeperiod=period)[-1]
    # Fallback: pandas-style EWM with alpha = 2/(n+1)
    alpha = 2 / (period + 1)
    ema = values[0]
    for v in values[1:]:
        ema = alpha * v + (1 - alpha) * ema
    return ema


def _rsi(values: np.ndarray, period: int) -> float:
    deltas = np.diff(values)
    if len(deltas) < period:
        return NA
    gains = np.where(deltas > 0, deltas, 0)[-period:]
    losses = np.where(deltas < 0, -deltas, 0)[-period:]
    avg_gain = gains.mean()
    avg_loss = losses.mean()
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


register("ta.sma", _PerBarFn("ta.sma", _sma))
register("ta.ema", _PerBarFn("ta.ema", _ema))
# RSI needs period+1 closes (so np.diff yields `period` deltas)
register("ta.rsi", _PerBarFn("ta.rsi", _rsi, window_extra=1))


# ---------------------------------------------------------------------------
# Multi-series wrapper for OHLC(V) indicators (ATR, ADX, Stoch, OBV, ...)
# ---------------------------------------------------------------------------

class _MultiSeriesFn:
    """Indicator that consumes several named series (e.g. ATR needs high/low/close).

    `series_names` is a tuple of `ctx.history` keys to pull. `np_fn` receives
    one numpy array per series (in declaration order) plus `period`.
    `window_extra` widens the slice (matches `_PerBarFn`).
    """

    def __init__(self, name: str, series_names: tuple[str, ...], np_fn,
                 window_extra=0):
        """`window_extra` may be an int or a callable `period -> int`."""
        self.name = name
        self.series_names = series_names
        self.np_fn = np_fn
        self.window_extra = window_extra

    def __call__(self, *args, **kwargs):
        raise NotImplementedError(
            "call _call_per_bar with (ctx, period [, ...]) instead"
        )

    def _resolve_extra(self, period: int) -> int:
        if callable(self.window_extra):
            return self.window_extra(period)
        return self.window_extra

    def _call_per_bar(self, ctx, period: int, *extra) -> float:
        window = period + self._resolve_extra(period)
        arrays = []
        for sname in self.series_names:
            history = ctx.history.get(sname)
            if history is None or len(history) < window:
                return NA
            vals = [history.get(i) for i in range(window)][::-1]
            if any(is_na(v) for v in vals):
                return NA
            arrays.append(np.array(vals, dtype=np.float64))
        result = self.np_fn(*arrays, period, *extra)
        if is_na(result):
            return NA
        return float(result)


# ---------------------------------------------------------------------------
# Task 11.2 — Batch 1: oscillators (Stoch, StochRSI, CCI, CMO, WPR, MOM, ROC, TSI, UO)
# ---------------------------------------------------------------------------

def _mom(values: np.ndarray, period: int) -> float:
    """Momentum: current - close[period] bars back."""
    return values[-1] - values[-(period + 1)] if len(values) > period else NA


def _roc(values: np.ndarray, period: int) -> float:
    """Rate of change: 100 * (current - past) / past."""
    if len(values) <= period:
        return NA
    past = values[-(period + 1)]
    if past == 0:
        return NA
    return 100.0 * (values[-1] - past) / past


def _cmo(values: np.ndarray, period: int) -> float:
    """Chande momentum oscillator: 100 * (sum_up - sum_down) / (sum_up + sum_down)."""
    deltas = np.diff(values)
    if len(deltas) < period:
        return NA
    up = np.where(deltas > 0, deltas, 0)[-period:].sum()
    down = np.where(deltas < 0, -deltas, 0)[-period:].sum()
    denom = up + down
    if denom == 0:
        return 0.0
    return 100.0 * (up - down) / denom


def _stoch(close: np.ndarray, high: np.ndarray, low: np.ndarray,
           period: int) -> float:
    """Pine ta.stoch: 100 * (close - lowest(low, n)) / (highest(high, n) - lowest(low, n))."""
    lo = low[-period:].min()
    hi = high[-period:].max()
    if hi == lo:
        return 0.0
    return 100.0 * (close[-1] - lo) / (hi - lo)


def _cci(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         period: int) -> float:
    """Commodity Channel Index over typical price."""
    tp = (high[-period:] + low[-period:] + close[-period:]) / 3.0
    sma = tp.mean()
    mean_dev = np.abs(tp - sma).mean()
    if mean_dev == 0:
        return 0.0
    return (tp[-1] - sma) / (0.015 * mean_dev)


def _wpr(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         period: int) -> float:
    """Williams %R: -100 * (highest_high - close) / (highest_high - lowest_low)."""
    hi = high[-period:].max()
    lo = low[-period:].min()
    if hi == lo:
        return 0.0
    return -100.0 * (hi - close[-1]) / (hi - lo)


def _tsi(values: np.ndarray, period: int, fast: int = 13) -> float:
    """True Strength Index: 100 * EWM(EWM(diff, long), short) / EWM(EWM(|diff|, long), short).

    Pine: `ta.tsi(source, short_length, long_length)`. The single-period
    `_PerBarFn` adapter passes only `period`, which we treat as the long
    smoothing length; `fast` defaults to 13 (Pine default short length).
    """
    slow = period
    diff = np.diff(values)
    if len(diff) < slow + fast:
        return NA
    # double-smoothed momentum
    alpha_s = 2 / (slow + 1)
    alpha_f = 2 / (fast + 1)

    def _ewm(arr, alpha):
        out = arr[0]
        for v in arr[1:]:
            out = alpha * v + (1 - alpha) * out
        return out

    # First-level EMA of last `slow + fast` diffs would be expensive; instead
    # compute full EWM chain on `diff` and `|diff|`.
    abs_diff = np.abs(diff)

    def _ewm_series(arr, alpha):
        out = np.empty_like(arr)
        out[0] = arr[0]
        for i in range(1, len(arr)):
            out[i] = alpha * arr[i] + (1 - alpha) * out[i - 1]
        return out

    s1 = _ewm_series(diff, alpha_s)
    s2 = _ewm(s1, alpha_f)
    a1 = _ewm_series(abs_diff, alpha_s)
    a2 = _ewm(a1, alpha_f)
    if a2 == 0:
        return 0.0
    return 100.0 * s2 / a2


def _uo(close: np.ndarray, high: np.ndarray, low: np.ndarray,
        period: int, p2: int = 14, p3: int = 28) -> float:
    """Ultimate Oscillator (Pine defaults: 7/14/28). `period` is shortest.

    bp_i = close_i - min(low_i, close_{i-1})
    tr_i = max(high_i, close_{i-1}) - min(low_i, close_{i-1})
    avg_n = sum(bp, n) / sum(tr, n)
    UO = 100 * (4*avg7 + 2*avg14 + avg28) / 7
    """
    # close array spans the full window: window = max(p1, p2, p3) + 1
    if len(close) < p3 + 1:
        return NA
    # prev-close shift
    prev_close = close[:-1]
    h = high[1:]
    l = low[1:]
    c = close[1:]
    bp = c - np.minimum(l, prev_close)
    tr = np.maximum(h, prev_close) - np.minimum(l, prev_close)

    def _avg(n):
        s_tr = tr[-n:].sum()
        if s_tr == 0:
            return 0.0
        return bp[-n:].sum() / s_tr

    return 100.0 * (4 * _avg(period) + 2 * _avg(p2) + _avg(p3)) / 7.0


register("ta.mom", _PerBarFn("ta.mom", _mom, window_extra=1))
register("ta.roc", _PerBarFn("ta.roc", _roc, window_extra=1))
register("ta.cmo", _PerBarFn("ta.cmo", _cmo, window_extra=1))
register(
    "ta.stoch",
    _MultiSeriesFn("ta.stoch", ("close", "high", "low"), _stoch),
)
register(
    "ta.cci",
    _MultiSeriesFn("ta.cci", ("close", "high", "low"), _cci),
)
register(
    "ta.wpr",
    _MultiSeriesFn("ta.wpr", ("close", "high", "low"), _wpr),
)
# Pine alias: willr == wpr
register(
    "ta.willr",
    _MultiSeriesFn("ta.willr", ("close", "high", "low"), _wpr),
)
# TSI needs `slow + fast + 1` closes; default fast=13 -> window_extra = 14 + slack.
register("ta.tsi", _PerBarFn("ta.tsi", _tsi, window_extra=lambda p: p + 14))
register(
    "ta.uo",
    _MultiSeriesFn("ta.uo", ("close", "high", "low"), _uo, window_extra=28),
)


# StochRSI: RSI of last `period` bars, then min/max-scaled across `smoothK` window.
# Pine: ta.stochrsi(source, lengthRSI, lengthStoch, smoothK, smoothD)
# We implement the simplest form: stochrsi_k = (rsi - min(rsi, n)) / (max(rsi, n) - min(rsi, n))
# Use a derived single-series wrapper that re-runs RSI on rolling windows.

def _stochrsi(values: np.ndarray, period: int) -> float:
    # Compute rolling RSI for the last `period` ending indices; then stoch over them.
    # Caller must have provided at least 2*period + 1 closes (window_extra=period+1).
    if len(values) < 2 * period + 1:
        return NA
    rsis = []
    for end in range(len(values) - period, len(values)):
        slice_ = values[end - period:end + 1]
        rsis.append(_rsi(slice_, period))
    rsis_arr = np.array([r for r in rsis if not is_na(r)], dtype=np.float64)
    if len(rsis_arr) == 0:
        return NA
    lo = rsis_arr.min()
    hi = rsis_arr.max()
    if hi == lo:
        return 0.0
    return (rsis_arr[-1] - lo) / (hi - lo)


register(
    "ta.stochrsi",
    _PerBarFn("ta.stochrsi", _stochrsi, window_extra=lambda p: p + 1),
)


# ---------------------------------------------------------------------------
# Task 11.2 — Batch 2: volatility (BB, ATR, ADX, DEV)
# ---------------------------------------------------------------------------


def _stdev(values: np.ndarray, period: int) -> float:
    """Pine `ta.stdev` (population std-dev over last `period` values)."""
    window = values[-period:]
    return float(np.std(window))


def _dev(values: np.ndarray, period: int) -> float:
    """Pine `ta.dev`: mean absolute deviation from the SMA over `period`."""
    window = values[-period:]
    return float(np.mean(np.abs(window - window.mean())))


def _bb_middle(values: np.ndarray, period: int) -> float:
    """Bollinger middle band == SMA. Pine: `ta.bb(source, length, mult)` returns
    [middle, upper, lower]. The v1 dispatcher only returns one scalar at a time,
    so we expose the middle band as `ta.bb` and the user can compute upper/lower
    from `ta.sma` + `ta.stdev * mult`.
    """
    return float(values[-period:].mean())


def _atr(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         period: int) -> float:
    """Average True Range — Wilder smoothing (RMA of true range)."""
    # caller supplied period+1 bars for prev-close access (window_extra=1)
    prev_close = close[:-1]
    h = high[1:]
    l = low[1:]
    tr = np.maximum.reduce(
        [h - l, np.abs(h - prev_close), np.abs(l - prev_close)]
    )
    # Wilder smoothing: average of first `period` TRs, then EMA-style with alpha=1/period
    if len(tr) < period:
        return NA
    atr = tr[:period].mean()
    alpha = 1 / period
    for v in tr[period:]:
        atr = alpha * v + (1 - alpha) * atr
    return float(atr)


def _adx(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         period: int) -> float:
    """Average Directional Index. Returns ADX (0..100).

    Wilder's smoothing on +DM, -DM, TR. Then DX = 100*|+DI - -DI|/(+DI + -DI).
    ADX = Wilder average of DX.
    """
    # Need 2*period bars of TR/DM history for ADX to stabilize.
    if len(close) < 2 * period + 1:
        return NA
    h = high
    l = low
    c = close
    up_move = h[1:] - h[:-1]
    down_move = l[:-1] - l[1:]
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    prev_close = c[:-1]
    hh = h[1:]
    ll = l[1:]
    tr = np.maximum.reduce([hh - ll, np.abs(hh - prev_close), np.abs(ll - prev_close)])

    def _wilder(arr, n):
        """Wilder-style smoothing returning the smoothed series (length len(arr)-n+1)."""
        out = np.empty(len(arr) - n + 1)
        out[0] = arr[:n].sum()
        for i in range(1, len(out)):
            out[i] = out[i - 1] - out[i - 1] / n + arr[n - 1 + i]
        return out

    tr_n = _wilder(tr, period)
    pdm_n = _wilder(plus_dm, period)
    mdm_n = _wilder(minus_dm, period)
    # avoid div-by-zero
    plus_di = np.where(tr_n == 0, 0.0, 100.0 * pdm_n / tr_n)
    minus_di = np.where(tr_n == 0, 0.0, 100.0 * mdm_n / tr_n)
    dx_denom = plus_di + minus_di
    dx = np.where(dx_denom == 0, 0.0, 100.0 * np.abs(plus_di - minus_di) / dx_denom)
    if len(dx) < period:
        return NA
    # Final ADX = Wilder average of last `period` DXs
    adx = dx[:period].mean()
    alpha = 1 / period
    for v in dx[period:]:
        adx = alpha * v + (1 - alpha) * adx
    return float(adx)


register("ta.stdev", _PerBarFn("ta.stdev", _stdev))
register("ta.dev", _PerBarFn("ta.dev", _dev))
register("ta.bb", _PerBarFn("ta.bb", _bb_middle))
register(
    "ta.atr",
    _MultiSeriesFn("ta.atr", ("close", "high", "low"), _atr, window_extra=1),
)
register(
    "ta.adx",
    _MultiSeriesFn("ta.adx", ("close", "high", "low"), _adx,
                   window_extra=lambda p: p + 1),
)


# ---------------------------------------------------------------------------
# Task 11.2 — Batch 3: volume + price summaries
# ---------------------------------------------------------------------------


def _obv(close: np.ndarray, volume: np.ndarray, period: int) -> float:
    """On-Balance Volume — cumulative sum of signed volume.

    Pine `ta.obv` returns the running OBV. We compute it over the supplied
    window only (initial value = first volume); good enough for v1 since the
    dispatcher rebuilds the window every bar.
    """
    if len(close) < 2:
        return 0.0
    deltas = np.sign(np.diff(close))
    signed_vol = deltas * volume[1:]
    return float(volume[0] + signed_vol.sum())


def _mfi(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         volume: np.ndarray, period: int) -> float:
    """Money Flow Index. 100 - 100/(1 + positive_money_flow/negative_money_flow)."""
    tp = (high + low + close) / 3.0
    mf = tp * volume
    tp_delta = np.diff(tp)
    if len(tp_delta) < period:
        return NA
    pos_mf = np.where(tp_delta > 0, mf[1:], 0.0)[-period:]
    neg_mf = np.where(tp_delta < 0, mf[1:], 0.0)[-period:]
    if neg_mf.sum() == 0:
        return 100.0
    mr = pos_mf.sum() / neg_mf.sum()
    return 100.0 - (100.0 / (1.0 + mr))


def _cmf(close: np.ndarray, high: np.ndarray, low: np.ndarray,
         volume: np.ndarray, period: int) -> float:
    """Chaikin Money Flow over `period` bars."""
    rng = high - low
    # Pine uses MF Multiplier = ((C-L)-(H-C)) / (H-L); guard zero-range bars.
    mfm = np.where(
        rng == 0,
        0.0,
        ((close - low) - (high - close)) / np.where(rng == 0, 1.0, rng),
    )
    mfv = mfm * volume
    denom = volume[-period:].sum()
    if denom == 0:
        return 0.0
    return float(mfv[-period:].sum() / denom)


def _medprice(high: np.ndarray, low: np.ndarray, period: int) -> float:
    """ta.medprice -> (high + low) / 2 at current bar (period unused)."""
    return float((high[-1] + low[-1]) / 2.0)


def _typprice(close: np.ndarray, high: np.ndarray, low: np.ndarray,
              period: int) -> float:
    """ta.typprice -> (high + low + close) / 3 at current bar."""
    return float((high[-1] + low[-1] + close[-1]) / 3.0)


def _weighted_close(close: np.ndarray, high: np.ndarray, low: np.ndarray,
                    period: int) -> float:
    """ta.weighted_close -> (high + low + 2*close) / 4 at current bar."""
    return float((high[-1] + low[-1] + 2 * close[-1]) / 4.0)


register(
    "ta.obv",
    _MultiSeriesFn("ta.obv", ("close", "volume"), _obv),
)
register(
    "ta.mfi",
    _MultiSeriesFn("ta.mfi", ("close", "high", "low", "volume"), _mfi,
                   window_extra=1),
)
register(
    "ta.cmf",
    _MultiSeriesFn("ta.cmf", ("close", "high", "low", "volume"), _cmf),
)
# medprice / typprice / weighted_close don't take a period -- we accept and ignore.
register(
    "ta.medprice",
    _MultiSeriesFn("ta.medprice", ("high", "low"), _medprice),
)
register(
    "ta.typprice",
    _MultiSeriesFn("ta.typprice", ("close", "high", "low"), _typprice),
)
register(
    "ta.weighted_close",
    _MultiSeriesFn("ta.weighted_close", ("close", "high", "low"), _weighted_close),
)


# ---------------------------------------------------------------------------
# Task 11.2 — Batch 4: statistical + crosses
# ---------------------------------------------------------------------------


def _highest(values: np.ndarray, period: int) -> float:
    return float(values[-period:].max())


def _lowest(values: np.ndarray, period: int) -> float:
    return float(values[-period:].min())


def _change(values: np.ndarray, period: int) -> float:
    """Pine `ta.change(source, length=1)`: source - source[length]."""
    if len(values) <= period:
        return NA
    return float(values[-1] - values[-(period + 1)])


def _linreg(values: np.ndarray, period: int) -> float:
    """Linear regression intercept at most-recent bar.

    Pine `ta.linreg(source, length, offset)` returns the regression line value
    at `offset` bars from the end. We only support `offset=0` (most-recent bar)
    in v1.
    """
    y = values[-period:]
    x = np.arange(period, dtype=np.float64)
    slope, intercept = np.polyfit(x, y, 1)
    return float(slope * (period - 1) + intercept)


def _percentrank(values: np.ndarray, period: int) -> float:
    """Percent rank of the current value within the last `period` observations.

    Pine: 100 * (count of values <= current) / (period + 1)... actually Pine
    reports % of bars in the lookback whose value is <= current. We use the
    common definition: 100 * rank / (n - 1).
    """
    window = values[-period:]
    current = window[-1]
    lower = (window < current).sum()
    equal = (window == current).sum() - 1  # exclude current itself
    n = len(window) - 1  # exclude current
    if n == 0:
        return 0.0
    return 100.0 * (lower + 0.5 * equal) / n


def _fwma(values: np.ndarray, period: int) -> float:
    """Fibonacci-weighted moving average.

    Weights are the first `period` Fibonacci numbers (normalized to sum=1).
    """
    fib = [1, 1]
    while len(fib) < period:
        fib.append(fib[-1] + fib[-2])
    w = np.array(fib[:period], dtype=np.float64)
    w /= w.sum()
    window = values[-period:]
    return float((window * w).sum())


def _alma(values: np.ndarray, period: int, offset: float = 0.85,
          sigma: float = 6.0) -> float:
    """Arnaud Legoux Moving Average.

    Pine: `ta.alma(series, length, offset, sigma)`. Without parser support for
    the extra args, we use the Pine defaults (offset=0.85, sigma=6).
    """
    window = values[-period:]
    m = offset * (period - 1)
    s = period / sigma
    i = np.arange(period, dtype=np.float64)
    w = np.exp(-((i - m) ** 2) / (2 * s * s))
    w /= w.sum()
    return float((window * w).sum())


def _macd(values: np.ndarray, period: int) -> float:
    """MACD line value at most-recent bar.

    Pine returns (macd, signal, histogram); v1 single-scalar dispatch returns
    only the MACD line. We treat `period` as the SLOW length and pin fast = period//2
    + 1 (close to Pine default fast=12 when slow=26). Signal smoothing is not
    applied here since we only return the line itself.
    """
    slow = period
    fast = max(2, slow // 2 + 1)
    if HAS_TALIB:
        macd, _sig, _hist = talib.MACD(values, fastperiod=fast,
                                       slowperiod=slow, signalperiod=9)
        return float(macd[-1])

    def _ewm_last(arr, n):
        alpha = 2 / (n + 1)
        out = arr[0]
        for v in arr[1:]:
            out = alpha * v + (1 - alpha) * out
        return out

    fast_ema = _ewm_last(values, fast)
    slow_ema = _ewm_last(values, slow)
    return float(fast_ema - slow_ema)


def _correlation(x: np.ndarray, y: np.ndarray, period: int) -> float:
    x_w = x[-period:]
    y_w = y[-period:]
    if x_w.std() == 0 or y_w.std() == 0:
        return 0.0
    return float(np.corrcoef(x_w, y_w)[0, 1])


# Crosses operate on current + previous scalar values (no history rebuild needed).
def _crossover(now1, now2, prev1, prev2):
    return prev1 <= prev2 and now1 > now2


def _crossunder(now1, now2, prev1, prev2):
    return prev1 >= prev2 and now1 < now2


def _cross(now1, now2, prev1, prev2):
    return _crossover(now1, now2, prev1, prev2) or _crossunder(
        now1, now2, prev1, prev2
    )


register("ta.highest", _PerBarFn("ta.highest", _highest))
register("ta.lowest", _PerBarFn("ta.lowest", _lowest))
register("ta.change", _PerBarFn("ta.change", _change, window_extra=1))
register("ta.linreg", _PerBarFn("ta.linreg", _linreg))
register("ta.percentrank", _PerBarFn("ta.percentrank", _percentrank))
register("ta.fwma", _PerBarFn("ta.fwma", _fwma))
register("ta.alma", _PerBarFn("ta.alma", _alma))
register("ta.macd", _PerBarFn("ta.macd", _macd))
register(
    "ta.correlation",
    _MultiSeriesFn(
        "ta.correlation",
        # Generic two-series correlator; caller picks which two series at call site.
        # In v1 we hard-bind it to ("close", "volume") as the most common pair —
        # other pairings can be added by registering aliases.
        ("close", "volume"),
        _correlation,
    ),
)
register("ta.crossover", _crossover)
register("ta.crossunder", _crossunder)
register("ta.cross", _cross)
