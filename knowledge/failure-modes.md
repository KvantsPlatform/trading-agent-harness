---
title: Failure Modes
last_reviewed: 2026-05-13
applies_to: all-stages
---

# Failure Modes

The eight ways AI-generated strategies most commonly fail when deployed.

## 1. Look-ahead bias

Using information at time T that wouldn't be available until T+1 (or later).
Examples:
- Computing today's RSI using today's *close* and triggering a trade at today's *open*.
- Using monthly-rebalanced index weights as if they were known intraday.
- Filtering universes by current-day market cap.

**Detection:** the look-ahead gate flags `input_offset < 0` and known leak
patterns. For deeper analysis, run paper-trading; if backtest Sharpe ≫ paper
Sharpe over a long window, suspect look-ahead.

## 2. Survivorship bias

Universe is silently restricted to assets that survived. Examples:
- "Top-10 by market cap *today*" excludes Luna, FTT, SRM, all 2022 blow-ups.
- "Top-20 stocks of S&P 500 *today*" excludes Lehman, Enron, GM.

**Detection:** universe should be **point-in-time** membership. The backtest
should run on the universe as it was at each historical moment.

## 3. Overfitting

Parameters tuned to maximize in-sample metric; OOS Sharpe collapses.
**Detection:** walk-forward IS/OOS gap. If IS Sharpe 1.8 and OOS 0.4, you've
overfit. The gate threshold is gap ≤ 0.5.

## 4. Regime shift

Strategy optimized on one regime, market moves to another.
**Detection:** backtest *per regime*. Strategy should produce positive Sharpe
in the target regime and not catastrophically lose in others.

## 5. Liquidity / capacity

Strategy backtests beautifully at $100 notional; ships at $1M and slippage
eats all the edge.
**Detection:** stress-test at realistic deployment size; check size vs ADV.

## 6. Sample selection bias

Strategy has 12 trades over 18 months and "Sharpe 2.0." Sharpe with n=12 is
statistically indistinguishable from random. The 12 trades probably cluster
in 2 specific windows.
**Detection:** sample-size gate (min 20 trades) + significance gate
(t-stat ≥ 2.0).

## 7. p-hacking

Researcher tried 100 strategies, kept the one with the best backtest.
That one is almost certainly a false positive.
**Mitigation:** pre-register hypothesis *before* seeing the backtest.
Approve/reject *before* running.

## 8. Cost under-modeling

Backtest used flat 0.05% per trade; reality is closer to 0.15% after slippage
+ funding + impact.
**Detection:** the cost gate requires 3× edge/cost ratio. See
`cost-awareness.md`.

## How to use this

When debugging an AI-generated strategy that "looks good" but you suspect
won't survive deployment, check this list one-by-one. The first 5-10 minutes
of suspicion almost always lands on one of these.
