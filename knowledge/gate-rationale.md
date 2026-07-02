---
title: Gate Rationale
last_reviewed: 2026-05-13
applies_to: harden-stage
---

# Gate Rationale

Why each of the six Phase-1 gates exists, what failure it prevents, and what
the threshold defaults represent.

## sample-size (min 20 trades)

**Prevents:** statistical noise masquerading as edge.

**Why 20:** with fewer than ~20 independent trades, the confidence interval
on Sharpe ratio is wider than the point estimate. Below 12, you can't
distinguish a +1.5 Sharpe strategy from a random one.

## costs (min 3× edge/cost ratio)

**Prevents:** strategies that win in backtest and lose in production due to
underestimated costs.

**Why 3×:** real slippage + adverse selection + funding-flip events are not
fully modeled. The buffer is the difference between backtest reality and
production reality.

## oos-gap (max 0.5 IS-OOS Sharpe gap)

**Prevents:** overfit strategies that don't generalize.

**Why 0.5:** empirical observation across hundreds of quant backtests: IS Sharpe
typically degrades by 0.3-0.6 OOS due to honest noise. A gap > 0.5 indicates
you've fit to noise, not signal.

## lookahead

**Prevents:** information leak from future bars into current decisions.

**Why static-only V1:** typed dataflow analysis catches more, but is heavy.
Phase 1 catches the obvious cases (`input_offset < 0`, future_*params,
use_current_close on entry).

## leverage (leverage × max_dd_pct ≤ 100)

**Prevents:** ruin from levered drawdowns.

**Why 100:** at 5× leverage and 20% historical DD, future DD has a real
chance of hitting 30-40% — at 5× that's account-killing. The 100 cap keeps
ruin probability bounded.

## significance (autocorr-corrected t-stat ≥ 2.0)

**Prevents:** edge claims that don't survive Newey-West-adjusted significance
testing.

**Why 2.0:** corresponds to ~p<0.05 one-sided. Autocorr correction is
essential — many strategies show inflated naive t-stats because daily returns
are serially correlated.

## How thresholds get tuned

Defaults are conservative guesses. After Phase 9 (deploy) ships and we have
live PnL data for shipped strategies, we'll recalibrate from observed
false-positive / false-negative rates.

## How users override

A user who wants to ship despite a gate failure must edit `GATE_TARGETS.md`
with a justification. The override + justification is recorded in the
strategy's brain for future audit.
