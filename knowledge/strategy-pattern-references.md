---
title: Strategy Pattern References
last_reviewed: 2026-06-04
applies_to: strategy-creation
---

# Strategy Pattern References

Use these references as hypothesis and structure guides, not as trading advice
and not as code to copy blindly. Public performance claims are historical,
source-specific, and often self-reported. Every candidate must still pass the
Kvants backtest, walk-forward, cost, significance, and sample-size gates.

## Licensing guardrail

- Prefer source-code references with explicit licenses, e.g. MIT on GitHub.
- TradingView open-source scripts are useful for inspection, but reposting or
  commercial reuse can require author permission under TradingView rules. Use
  their ideas only as abstract patterns unless the license is explicit.
- If a reference source has no clear license, convert the idea into a fresh
  node graph and cite the source in the rationale. Do not paste source code.

## High-value references

| Pattern | Best fit | Reference signal | How to adapt in Kvants |
|---|---|---|---|
| Crypto volatility-squeeze momentum breakout | ETH/BTC/SOL, 1H-8H, especially 2H | GeekTrade ETH Momentum Breakout, MIT source. Self-reported 2H ETH Oct 2020-Feb 2026: +197%, profit factor 3.08, 56% win rate, ~14% peak drawdown, ~12 trades/year. | Bollinger Bands inside Keltner squeeze, release window, ATR-margin breakout, volume spike, momentum confirmation, RSI extreme guard, daily regime filter, cooldown, ATR stop/trail. Generate few, high-conviction trades. |
| Crypto capitulation reversal with peak trail | BTC/ETH/SOL, 5m-15m | GeekTrade Dump Reversal Peak Trail v2, MIT source. No hard audited return in README; valuable as a non-repainting reversal architecture. | Detect single-bar break of prior N-day low, arm state, require confirmed green close plus rebound/flatness filters, then trail by retrace from peak. Keep long-only unless user asks otherwise. |
| Opening range breakout | NQ/ES/GC/CL futures, 1m-15m regular session | PineScriptForge NQ ORB self-reported Jan 2023-Mar 2026: profit factor 1.70, Sharpe 2.31, max drawdown 5.4%, 684 trades after friction. | First 30-minute range, break above/below range with volume or volatility confirmation, stop near midpoint/opposite range, target 1R or ATR trail. Add session filter and news-risk caution. |
| Volume-price divergence reversal | NQ or high-volume futures, usually 15m | PineScriptForge NQ Volume-Price Divergence self-reported Jan 2023-Mar 2026: profit factor 1.89, max drawdown 3.1%, 608 trades after friction. | Fade exhaustion: new price high with weaker volume for shorts, or new low with weaker sell volume for longs. Needs volume SMA, swing high/low windows, and strict stop. |
| Z-score mean reversion | Index futures and liquid majors, 1H-4H-Daily | PineScriptForge NQ Z-score Reversion self-reported Jan 2023-Mar 2026: profit factor 1.48, max drawdown 12.1%, 304 trades after friction. | Rolling mean/stddev, enter at +/-2.0 z-score, exit near +/-0.5, stop beyond +/-3.0. Use only in range/chop regimes; disable during strong trend regimes. |
| Supertrend trend following | Futures or crypto majors, 15m-4H-Daily | PineScriptForge MYM/MES SuperTrend pages report PF >2 after friction over Jan 2023-Mar 2026. Internal Kvants BTCUSDT 4H 2024-05-25 to 2026-05-25 sweep found +30.533%, Sharpe 0.889, max DD 24.511%, PF 1.158. | Use as a simple trend baseline, not a final alpha. Prefer supertrend flip with regime filter, ATR stop/trail, and conservative sizing. Validate across assets because Supertrend fails badly on some contracts. |
| Donchian breakout with trend filter | Swing trend following, 4H-Daily | TradingView Donchian Breakout by millerrh. Useful release notes: separate upper/lower lookbacks, higher-timeframe MA filter, ADR filter, tighter initial stop then wider trailing stop. | Channel breakout, HTF MA slope/position filter, ADR/range quality filter, lower-channel or ATR trailing stop. Good candidate for positive-skew trend systems. |

## Negative references

- `exports/kvants_btcusdt_hindsight_long_short.pine` is a curve-fitted
  historical example. Use it to teach overfitting risk, never as a strategy
  template.
- `shared/strategy-json-reference.json` is only a JSON-shape reference. Its
  RSI/EMA/Bollinger wiring is intentionally generic and must not be copied as
  alpha logic.

## Generation rules for the agent

1. Pick exactly one edge archetype before writing the graph: momentum,
   mean-reversion, breakout, reversal, or trend-following.
2. Pre-register the hypothesis before seeing the backtest.
3. Generate 3-5 compact variants of the chosen archetype rather than one large
   indicator stack.
4. Use realistic frictions and reject candidates with too few trades, excessive
   drawdown, weak cost survival, or unstable walk-forward results.
5. Prefer simple, robust parameter ranges over sharp optima from a single
   historical window.
6. Preserve reference lineage in the rationale: source, timeframe, asset class,
   and why the pattern was adapted.

## Source URLs

- GeekTrade strategies: https://github.com/grinay/geektrade-strategies
- ETH Momentum Breakout: https://github.com/grinay/geektrade-strategies/tree/main/strategies/eth-momentum-breakout
- Dump Reversal Peak Trail v2: https://github.com/grinay/geektrade-strategies/tree/main/strategies/dump-reversal-peak-trail-v2
- TradingView Donchian Breakout: https://www.tradingview.com/script/hyYvFjux-Donchian-Breakout-Strategy/
- PineScriptForge ORB NQ: https://pinescriptforge.com/NQ/opening-range-breakout/backtest
- PineScriptForge Volume-Price Divergence NQ: https://pinescriptforge.com/nq/volume-price-divergence/backtest
- PineScriptForge Z-score Reversion NQ: https://pinescriptforge.com/nq/z-score-reversion/backtest
- PineScriptForge SuperTrend: https://pinescriptforge.com/strategy/supertrend
