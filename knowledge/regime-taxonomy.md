---
title: Regime Taxonomy
last_reviewed: 2026-05-13
applies_to: all-stages
---

# Regime Taxonomy

Most edges work in some regimes and fail in others. A strategy that doesn't
state which regime it's targeting is incomplete. Four canonical regimes:

## Bull (trending up)

- **Detection:** 30d realized vol below 60th percentile; ADX > 25 with rising
  +DI; 50d SMA above 200d SMA; price above both.
- **Behavior:** trends persist, mean-reversion entries lose, breakouts work.
- **What works:** trend-following, breakout, carry trades (long-biased).
- **What fails:** RSI-fade longs at "overbought" levels (RSI keeps trending higher).

## Bear (trending down)

- **Detection:** 50d SMA below 200d SMA; ADX > 25 with rising -DI; declining highs.
- **Behavior:** mirrors bull but with asymmetric tail risk (faster moves down).
- **What works:** trend-following shorts; mean-reversion *shorts* on bounces.
- **What fails:** "buy the dip" longs without regime filter.

## Chop (range-bound)

- **Detection:** ADX < 18 over 30d; realized vol below 40th percentile; price
  oscillating in a clear range.
- **Behavior:** support/resistance hold; momentum signals false-fire.
- **What works:** mean-reversion (RSI fades, BB squeeze plays); range
  scalping; vol selling.
- **What fails:** trend-following (false breakouts repeatedly).

## Shock (crisis / structural break)

- **Detection:** 1-day realized vol > 95th percentile; correlations across
  assets converging toward 1.0; liquidity (order book depth) collapsing.
- **Behavior:** all historical relationships break. Strategies optimized in
  normal regimes can blow up here.
- **What works:** *kill switches.* Most strategies should not trade through
  shocks. The rare strategies that work are tail-hedge longs (long vol, OTM
  puts) and disciplined liquidation buyers with deep capital.
- **What fails:** everything that assumes stationarity.

## How to use this in a strategy

1. State which regime your edge works in (in hypothesis card).
2. Add a regime detector node that filters trades to the target regime.
3. Backtest **per regime** — your strategy must show positive edge in the
   target regime AND demonstrate it doesn't catastrophically lose in others.

## Common mistakes

- Backtesting only on a single regime (usually 2021-2024 bull) and shipping
  to a market that's transitioning to chop.
- Optimizing parameters on the bull regime then deploying in chop — most
  strategies have inverted parameter sweet spots between regimes.

## See also

- `edge-categories.md` — which edges work in which regimes
- `failure-modes.md` — regime-shift failures
