---
title: Venue Microstructure
last_reviewed: 2026-05-13
applies_to: all-stages
---

# Venue Microstructure

Per-venue particulars that shape what strategies actually work there.

## Binance USDT-M Perpetual Futures

- **Fees (base tier):** taker 0.04% (4 bps), maker 0.02% (2 bps). VIP tiers
  go to 0.014% / -0.01% (maker rebate).
- **Funding:** every 8 hours at 00:00, 08:00, 16:00 UTC. Funding is settled
  on open positions only.
- **Lot size:** $5 minimum notional; 0.001 BTC increment for BTC contracts.
- **Liquidity:** deepest in the space for BTC/ETH; thinner alts.
- **Quirks:**
  - Funding can swing widely; positive funding > 0.05% per 8h is "very long
    crowded" and often precedes a reversal.
  - During flash crashes, the matching engine has paused briefly — limit
    orders that look like they should fill don't.

## Bybit Linear Perpetuals

- **Fees:** taker 0.055%, maker 0.02%.
- **Funding:** every 8 hours.
- **Quirks:** maker rebate tier kicks in at lower volume than Binance; good
  venue for high-frequency makers.

## OKX Perpetual Swaps

- **Fees:** taker 0.05%, maker 0.02%.
- **Funding:** every 8 hours.
- **Quirks:** Asia-time liquidity peak (matches Beijing trading hours); poor
  liquidity at US night.

## Hyperliquid Perpetuals

- **Fees:** taker 0.035%, maker 0.01%.
- **Funding:** **every 1 hour** (much faster than CEX).
- **Lot size:** $10 minimum.
- **Quirks:**
  - DEX architecture; on-chain settlement.
  - Order book is rebuilt fresh every block (~1s); HFT strategies see
    different microstructure than CEX.
  - Funding cadence means strategies that "hold through funding" pay 8x more
    funding events than on Binance for the same hold time.

## Cross-venue notes

- **Basis:** Binance perp typically trades at a premium to spot in bull
  regimes (positive basis); flips negative in bear.
- **Correlation across venues:** very high during normal markets (>0.99);
  decorrelates briefly during shocks as liquidity migrates.

## How to use

When the user says "trade on Binance," look up its fee schedule and funding
cadence here before designing. The cost model picks these up automatically
from `broker_venue_catalog.cost_profile`.
