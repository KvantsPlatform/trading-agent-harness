---
title: Edge Categories
last_reviewed: 2026-05-13
applies_to: all-stages
---

# Edge Categories

Every trading strategy expresses one of a small number of underlying edges.
Naming the edge first helps avoid template-cargo-culting.

## Momentum (continuation)

- **Claim:** "Trends persist longer than random."
- **Typical horizons:** 1d to 90d in crypto; 3m-12m in equities.
- **Mechanism:** slow information diffusion, herding, momentum traders chasing.
- **Decay:** half-life ~60-90 days observed empirically; can be wiped by
  regime shift.
- **Crowding indicator:** when CTA / momentum funds report record AUM, expect
  a sharp reversal (the 2020 momentum crash, 2018 short-vol unwind).
- **Suitable assets:** liquid majors (BTC, ETH); breaks down on illiquid alts.

## Mean reversion

- **Claim:** "Prices revert toward an anchor (moving average, level, vol cone)."
- **Typical horizons:** intraday to 5d.
- **Mechanism:** overreaction, forced liquidation, market-maker inventory rebalance.
- **Decay:** very fast in popular setups (RSI<25 BTC reverts in hours, not days).
- **Crowding indicator:** funding flips negative on lower lows ($\Rightarrow$
  shorts are paying longs to hold — the reversion has already happened by the
  time RSI<25 fires).
- **Suitable assets:** majors and large alts; breaks in shocks.

## Carry

- **Claim:** "Earn yield from holding a position (funding, basis, dividend)."
- **Typical horizons:** weeks to months.
- **Mechanism:** structural supply/demand for the asset's yield.
- **Decay:** rate compression as more capital chases.
- **Crypto examples:** funding-rate harvesting (long perp + short spot), basis
  trades (spot vs futures spread).

## Basis / arbitrage

- **Claim:** "Two related instruments converge."
- **Typical horizons:** seconds to days.
- **Mechanism:** market structure mispricing (e.g., spot-futures basis,
  cross-venue arb, calendar spreads).
- **Decay:** vanishes when arb capital arrives; latency matters.
- **Capacity:** small; HFT-dominated.

## Volatility selling

- **Claim:** "Implied vol > realized vol on average; sell the difference."
- **Typical horizons:** option expiries (weekly / monthly).
- **Mechanism:** risk premium for taking on tail risk.
- **Decay:** none structurally, but blow-up risk every few years (Aug 2024,
  Feb 2018, Mar 2020).
- **Crowding indicator:** record short-vol open interest before regime shifts.

## Microstructure

- **Claim:** "Order book imbalance / queue dynamics predict next price move."
- **Typical horizons:** milliseconds to minutes.
- **Mechanism:** order flow, liquidity-taking behavior.
- **Decay:** brutal; alphas decay in months.
- **Capacity:** very small; HFT-dominated.

## How to use

Tag your strategy with **one** edge from this list in the hypothesis card.
"It's momentum AND mean reversion" almost always means "I don't know what
the edge is."

## See also

- `regime-taxonomy.md` — which regimes each edge thrives in
- `failure-modes.md` — how each edge typically fails
