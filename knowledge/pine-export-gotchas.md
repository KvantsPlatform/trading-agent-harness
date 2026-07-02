---
title: Pine Export Gotchas
last_reviewed: 2026-05-13
applies_to: export-stage
---

# Pine Export Gotchas

Known pitfalls when converting Kvants graphs to Pine v6 for TradingView.

## 1. Variable shadowing

Pine v6 forbids redefining a variable in the same scope. The exporter
suffixes with `_2`, `_3`, etc., but if you have many `ema` nodes the names
get long.

## 2. `request.security` lookahead

Don't fetch other-timeframe series with `lookahead=barmerge.lookahead_on` —
that leaks future data. Always use `lookahead_off`.

## 3. Strategy vs indicator scripts

For backtesting, use `strategy(...)`. For overlays / signals only, use
`indicator(...)`. The exporter chooses based on whether the graph has any
execution nodes.

## 4. Default order_size precision

TradingView's strategy.entry uses `default_qty_type=strategy.percent_of_equity`
by default. The exporter sets explicit qty for clarity. Don't rely on Pine's
default sizing.

## 5. Plot limits

Pine allows at most 64 plots per script. Strategies with many indicators may
hit this. The exporter drops plots that aren't referenced by entry/exit
conditions.

## 6. Time-based filters

TradingView session times are user-local; the exporter normalizes to UTC for
crypto. Verify session settings match expected venue trading hours.

## 7. NaN propagation

`na` values propagate. If a moving-average lookback hasn't filled yet, the
strategy will trade nothing for the first N bars. This is correct behavior
but may confuse users — exporter adds a comment explaining.

## See also

- `failure-modes.md` — look-ahead bias generally
