"""Signal Analyzer — Gate 0 statistical core.

Operates on a trigger ledger (one row per signal firing with concurrent
context + forward returns at multiple horizons). The analyzer:
  1. Runs a two-tailed t-test per horizon to test whether mean directional
     return is significantly different from zero.
  2. Computes hit rate and fee-adjusted hit rate.
  3. Quintile analysis to test whether stronger signals → higher returns
     (the dose-response check).
  4. Regime decomposition to test whether the edge is regime-dependent.
  5. Time-of-day analysis.
  6. Lag-1 autocorrelation of returns.
  7. Verdict: PASS / WARNING / FAIL / INSUFFICIENT_DATA.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats


HORIZONS = ["1m", "5m", "15m", "1h", "4h", "24h"]


@dataclass
class HorizonResult:
    horizon: str
    n_observations: int
    mean_return_bps: float
    std_return_bps: float
    t_statistic: float
    p_value: float
    significant: bool
    hit_rate: float
    fee_adjusted_hit_rate: float
    quintile_returns: list[float]
    quintile_monotonic: bool

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__


@dataclass
class SignalLoggerReport:
    strategy_id: int
    total_triggers: int
    observation_days: int
    horizons: list[HorizonResult]
    best_horizon: HorizonResult | None
    round_trip_cost_bps: float
    signal_cost_ratio: float
    verdict: str
    reason: str
    regime_results: dict[str, dict[str, Any]]
    hourly_hit_rates: dict[int, float]
    return_autocorrelation: float
    annualised_return_estimate_pct: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "total_triggers": self.total_triggers,
            "observation_days": self.observation_days,
            "horizons": [h.to_dict() for h in self.horizons],
            "best_horizon": self.best_horizon.to_dict() if self.best_horizon else None,
            "round_trip_cost_bps": self.round_trip_cost_bps,
            "signal_cost_ratio": self.signal_cost_ratio,
            "verdict": self.verdict,
            "reason": self.reason,
            "regime_results": self.regime_results,
            "hourly_hit_rates": self.hourly_hit_rates,
            "return_autocorrelation": self.return_autocorrelation,
            "annualised_return_estimate_pct": self.annualised_return_estimate_pct,
        }


def analyze_triggers(
    triggers_df: pd.DataFrame,
    *,
    strategy_id: int,
    round_trip_cost_bps: float,
) -> SignalLoggerReport:
    n_total = len(triggers_df)

    if n_total < 30:
        return SignalLoggerReport(
            strategy_id=strategy_id,
            total_triggers=n_total,
            observation_days=0,
            horizons=[],
            best_horizon=None,
            round_trip_cost_bps=round_trip_cost_bps,
            signal_cost_ratio=0.0,
            verdict="INSUFFICIENT_DATA",
            reason=f"Need ≥30 triggers, have {n_total}. Keep running the logger.",
            regime_results={},
            hourly_hit_rates={},
            return_autocorrelation=0.0,
        )

    horizon_results: list[HorizonResult] = []
    for h in HORIZONS:
        col = f"fwd_{h}_bps"
        if col not in triggers_df.columns:
            continue
        returns = triggers_df[col].dropna().values
        if len(returns) < 20:
            continue
        result = _analyze_horizon(h, returns, triggers_df, col, round_trip_cost_bps)
        horizon_results.append(result)

    significant = [h for h in horizon_results if h.significant]
    best = max(significant, key=lambda h: h.mean_return_bps) if significant else None

    signal_cost_ratio = (best.mean_return_bps / round_trip_cost_bps) if (best and round_trip_cost_bps > 0) else 0.0

    regime_results = _regime_breakdown(triggers_df)
    hourly_hit_rates = _hourly_analysis(triggers_df)

    autocorr = 0.0
    if best:
        col = f"fwd_{best.horizon}_bps"
        if col in triggers_df.columns:
            arr = triggers_df[col].dropna().values
            autocorr = _return_autocorrelation(arr)

    days = 0
    if "timestamp_utc" in triggers_df.columns and len(triggers_df) > 1:
        ts = pd.to_datetime(triggers_df["timestamp_utc"])
        days = max(1, int((ts.max() - ts.min()).total_seconds() // 86400))

    annual_estimate = 0.0
    if best and days > 0:
        triggers_per_day = n_total / days
        ev_per_trade = best.mean_return_bps - round_trip_cost_bps
        annual_estimate = (ev_per_trade * triggers_per_day * 365) / 100  # bps → %

    verdict, reason = _verdict(best, signal_cost_ratio, round_trip_cost_bps)

    return SignalLoggerReport(
        strategy_id=strategy_id,
        total_triggers=n_total,
        observation_days=days,
        horizons=horizon_results,
        best_horizon=best,
        round_trip_cost_bps=round_trip_cost_bps,
        signal_cost_ratio=round(signal_cost_ratio, 2),
        verdict=verdict,
        reason=reason,
        regime_results=regime_results,
        hourly_hit_rates=hourly_hit_rates,
        return_autocorrelation=round(autocorr, 3),
        annualised_return_estimate_pct=round(annual_estimate, 2),
    )


def _analyze_horizon(
    horizon: str,
    returns: np.ndarray,
    triggers: pd.DataFrame,
    col: str,
    round_trip_bps: float,
) -> HorizonResult:
    n = len(returns)
    mean_ret = float(np.mean(returns))
    std_ret = float(np.std(returns, ddof=1)) if n > 1 else 0.0

    if std_ret > 0:
        t_stat = mean_ret / (std_ret / math.sqrt(n))
        p_value = float(2 * (1 - stats.t.cdf(abs(t_stat), df=n - 1)))
    else:
        t_stat = 0.0
        p_value = 1.0

    hit_rate = float(np.mean(returns > 0))
    half_rt = round_trip_bps / 2
    fee_adj_hit = float(np.mean(returns > half_rt))

    quintiles, monotonic = _quintile_analysis(triggers, col)

    return HorizonResult(
        horizon=horizon,
        n_observations=n,
        mean_return_bps=round(mean_ret, 2),
        std_return_bps=round(std_ret, 2),
        t_statistic=round(t_stat, 3),
        p_value=round(p_value, 4),
        significant=p_value < 0.05,
        hit_rate=round(hit_rate, 3),
        fee_adjusted_hit_rate=round(fee_adj_hit, 3),
        quintile_returns=quintiles,
        quintile_monotonic=monotonic,
    )


def _quintile_analysis(triggers: pd.DataFrame, return_col: str) -> tuple[list[float], bool]:
    if "signal_strength" not in triggers.columns or return_col not in triggers.columns:
        return [0.0] * 5, False
    df = triggers[["signal_strength", return_col]].dropna()
    if len(df) < 25:
        return [0.0] * 5, False
    if df["signal_strength"].nunique() < 5:
        # Fall back: bin by index into 5 chunks (still informative for time-ordered triggers)
        df = df.sort_values("signal_strength" if df["signal_strength"].nunique() > 1 else return_col)
        chunks = np.array_split(df, 5)
        means = [float(c[return_col].mean()) for c in chunks]
    else:
        try:
            df["q"] = pd.qcut(df["signal_strength"], 5, labels=[1, 2, 3, 4, 5], duplicates="drop")
            grouped = df.groupby("q", observed=True)[return_col].mean()
            means = [round(float(grouped.get(i, 0.0)), 2) for i in range(1, 6)]
        except ValueError:
            return [0.0] * 5, False
    monotonic = all(means[i] <= means[i + 1] for i in range(len(means) - 1))
    return [round(m, 2) for m in means], monotonic


def _regime_breakdown(triggers: pd.DataFrame) -> dict[str, dict[str, Any]]:
    if "regime_label" not in triggers.columns:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for regime in triggers["regime_label"].dropna().unique():
        regime_df = triggers[triggers["regime_label"] == regime]
        if len(regime_df) < 5:
            continue
        regime_horizons: dict[str, dict[str, Any]] = {}
        for h in ("1h", "4h"):
            col = f"fwd_{h}_bps"
            if col not in regime_df.columns:
                continue
            returns = regime_df[col].dropna().values
            if len(returns) < 5:
                continue
            regime_horizons[h] = {
                "mean_return_bps": round(float(np.mean(returns)), 2),
                "hit_rate": round(float(np.mean(returns > 0)), 3),
                "n": int(len(returns)),
            }
        if regime_horizons:
            out[str(regime)] = regime_horizons
    return out


def _hourly_analysis(triggers: pd.DataFrame) -> dict[int, float]:
    if "timestamp_utc" not in triggers.columns or "fwd_4h_bps" not in triggers.columns:
        return {}
    df = triggers.copy()
    df["hour"] = pd.to_datetime(df["timestamp_utc"]).dt.hour
    out: dict[int, float] = {}
    for hour in range(24):
        bucket = df[df["hour"] == hour]["fwd_4h_bps"].dropna()
        if len(bucket) >= 3:
            out[hour] = round(float(np.mean(bucket > 0)), 3)
    return out


def _return_autocorrelation(returns: np.ndarray) -> float:
    if len(returns) < 10 or np.std(returns) < 1e-9:
        return 0.0
    return float(np.corrcoef(returns[:-1], returns[1:])[0, 1])


def _verdict(best: HorizonResult | None, signal_cost_ratio: float, round_trip_bps: float) -> tuple[str, str]:
    if best is None:
        return "FAIL", "No horizon shows statistically significant predictive power (all p ≥ 0.05)."
    if best.fee_adjusted_hit_rate < 0.52:
        return "FAIL", (
            f"Fee-adjusted hit rate is {best.fee_adjusted_hit_rate:.1%} at the {best.horizon} horizon. "
            f"After costs, this is coin-flip territory."
        )
    if signal_cost_ratio < 1.5:
        return "FAIL", (
            f"Signal delivers {best.mean_return_bps:.1f} bps but round-trip cost is "
            f"{round_trip_bps:.1f} bps. Signal/cost ratio: {signal_cost_ratio:.1f}× "
            f"(need ≥1.5× to clear the hard floor; ≥3× for a clean PASS). "
            f"The fees eat the edge."
        )
    if not best.quintile_monotonic:
        return "WARNING", (
            f"Significant at {best.horizon} (p={best.p_value:.4f}, mean={best.mean_return_bps:.1f} bps) "
            f"but quintile analysis is NOT monotonic — stronger signals don't produce proportionally "
            f"better returns. The edge may be unstable."
        )
    if signal_cost_ratio < 3.0:
        return "WARNING", (
            f"Significant (p={best.p_value:.4f}) with monotonic quintiles, but signal/cost ratio is "
            f"{signal_cost_ratio:.1f}× (target ≥3×). Profitable but thin margin."
        )
    return "PASS", (
        f"{best.mean_return_bps:.1f} bps mean directional return at {best.horizon} (p={best.p_value:.4f}). "
        f"Hit rate {best.hit_rate:.1%}. Fee-adjusted {best.fee_adjusted_hit_rate:.1%}. "
        f"Signal/cost ratio {signal_cost_ratio:.1f}×. Quintiles monotonic. Proceed to backtest."
    )
