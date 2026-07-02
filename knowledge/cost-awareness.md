---
title: Cost Awareness
last_reviewed: 2026-05-13
applies_to: all-stages
---

# Cost Awareness

The most common silent killer of an AI-generated strategy is "the backtest
looked great but production loses money." Almost always: costs were
under-modeled.

## The 3× rule

A strategy's gross edge per trade should be **at least 3× total round-trip
cost** before it's considered shippable. Why 3×: because backtest costs are
always optimistic — real slippage is worse than modeled, real fills are slower
than modeled, real adverse selection isn't modeled at all. The 3× buffer is
where strategies survive contact with reality.

## Round-trip cost components

For a perp trade on Binance USDT-M:

| Component | Typical (BPS) | Notes |
|---|---|---|
| Taker fee × 2 | 8 | 4 bps each side |
| Slippage × 2 | 4-30 | Scales with size / orderbook depth |
| Funding (per 8h window held) | 1-10 | Skewed; positive funding hurts longs |
| Impact (size > 0.1% ADV) | 0-50 | Almgren-Chriss square-root model |

A 1h-hold long perp at moderate size lives near the 12-20 bps round-trip mark.

## Funding cadence per venue

- **Binance USDT-M perp:** every 8 hours at 00:00, 08:00, 16:00 UTC
- **Bybit linear perp:** every 8 hours (same cadence as Binance)
- **OKX perp:** every 8 hours
- **Hyperliquid perp:** every 1 hour (much faster funding cycle)
- **dYdX v4:** continuous (settled hourly, computed per block)

Funding-aware entry timing: avoid entering a long 15 minutes before the funding
window if funding is positive — you'll pay funding immediately.

## Slippage rules of thumb

- < 0.1% of 10-min ADV: negligible (< 1 bp)
- 0.1-1% of ADV: linear, ~1-3 bps per 1% of ADV
- 1-5% of ADV: super-linear, use depth-aware slippage if orderbook available
- > 5% of ADV: very expensive; consider VWAP/TWAP execution

## When costs override edge

If a strategy's signal has 8 bps mean return per trade and round-trip costs
are 12 bps, the net expectancy is -4 bps. **Such a strategy will lose money
regardless of how good the signal looks** — it cannot ship. Fixes:

1. Raise entry threshold to filter to higher-conviction signals (higher gross edge per trade)
2. Hold longer to amortize the fixed-cost portion across more PnL
3. Use maker fills (cuts fee from 8 bps to 4 bps round trip)
4. Switch to a lower-fee venue

## See also

- `failure-modes.md` — what happens when costs aren't honored
- `venue-microstructure.md` — exact fee schedules per venue
- `gate-rationale.md` — why the cost-ratio gate exists
