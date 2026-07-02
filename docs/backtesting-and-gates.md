# Backtesting and gates

This document covers the validation stack: the cost model, the fill model, the
window guardrail, walk-forward analysis, the gate set, significance testing,
parameter sweeps, and zero-trade diagnosis — and how to read the numbers
without fooling yourself.

The design bias throughout is a preference for false negatives. The harness
would rather reject a strategy that might have worked than approve one because
an agent found an optimistic artifact. Passing every gate means the strategy
survived the configured checks on the configured window. It does not mean the
strategy will make money.

All commands below run from a repo checkout with
`PYTHONPATH=. python -m harness_cli.main …` (or just `harness …` after
`pip install -e .`). Examples use `KVANTS_FORCE_SYNTHETIC=1` so they are
reproducible without network access; real runs pull OHLCV through CCXT public
endpoints (no API keys needed).

## Cost model

### Venue cost profiles

Every venue in `harness_core/broker_venue_catalog.py` carries a
`cost_profile` used by the cost model and by the learning loop's fallback cost
baseline:

| Venue | Kind | Taker | Maker | Funding cadence (h) | Typical 10-min ADV ($) | Impact k | Slippage bps per % ADV |
|---|---|---|---|---|---|---|---|
| binance | cex | 0.0004 | 0.0002 | 8 | 80,000,000 | 0.40 | 1.5 |
| bybit | cex | 0.00055 | 0.0002 | 8 | 40,000,000 | 0.40 | 1.8 |
| coinbase | cex | 0.0006 | 0.0004 | 8 | 25,000,000 | 0.40 | 2.0 |
| kraken | cex | 0.0004 | 0.0002 | 4 | 20,000,000 | 0.45 | 2.0 |
| kucoinfutures | cex | 0.0006 | 0.0002 | 8 | 15,000,000 | 0.50 | 2.5 |
| okx | cex | 0.0005 | 0.0002 | 8 | 35,000,000 | 0.45 | 2.0 |
| aster | dex | 0.0005 | 0.0002 | 8 | 5,000,000 | 0.60 | 3.5 |
| gmx | dex | 0.0007 | 0.0003 | 1 | 10,000,000 | 0.60 | 4.0 |
| hyperliquid | dex | 0.00035 | 0.0001 | 1 | 25,000,000 | 0.50 | 2.5 |
| lighter | dex | 0.0004 | 0.0001 | 1 | 5,000,000 | 0.60 | 3.5 |
| dydx | dex | 0.0005 | 0.0002 | 1 | 15,000,000 | 0.50 | 3.0 |
| alpaca | stock_broker | 0.0 | 0.0 | 0 | 50,000,000 | 0.30 | 1.5 |

These numbers are hand-curated estimates, not live fee schedules. Treat them
as order-of-magnitude anchors and recalibrate against your own fills (see
[learning-loop.md](learning-loop.md), cost calibration).

### Round-trip composition

`harness_core.engine.costs.cost_model.round_trip_cost` composes four
components into a `CostBreakdown` (all USD, plus `per_unit_bps` over notional):

- Fees — taker (or maker with `use_maker=True`) charged on both legs.
- Slippage — estimated separately for entry and exit
  (`harness_core/engine/costs/slippage.py`). If you pass an order book it
  walks the levels and prices the fill against mid; if the book is too thin
  for the notional it falls back to a flat 50 bps with a warning. Without a
  book it uses the ADV heuristic:
  `slippage_bps = pct_of_10min_adv × default_slippage_bps_per_pct_adv`.
- Funding — `harness_core/engine/costs/funding.py` counts discrete funding
  windows crossed at the venue's cadence (UTC-anchored boundaries; entry
  exactly on a boundary counts, exit exactly on one does not). Positive rate
  means longs pay; shorts receive.
- Impact — `harness_core/engine/costs/impact.py`, a square-root model
  (`impact_bps = k × sqrt(pct_of_10min_adv)`), zero below 0.1 % of ADV,
  charged on both legs.

Query it before you design an entry, not after:

```bash
harness cost-model --venue binance --asset BTC-USDT-PERP --notional 25000 --side long --hours-held 12
```

```json
{
  "venue": "binance",
  "asset": "BTC-USDT-PERP",
  "taker_fee": 20.0,
  "slippage": 0.23437499999999997,
  "funding": 5.0,
  "impact": 0.0,
  "total": 25.234375,
  "per_unit_bps": 10.09375,
  "detail": {
    "slippage_entry": {"slippage_bps": 0.046875, "mode": "adv-heuristic", "detail": {"pct_adv": 0.03125}},
    "impact": {"impact_bps": 0.0, "mode": "below-threshold", "detail": {"pct_adv": 0.03125}}
  }
}
```

If your expected edge per trade is below `per_unit_bps`, the strategy loses
money after costs regardless of what the gross backtest says. The same
computation is exposed as the MCP tool `cost_model` and as
`POST /api/cost-model` on `harness-api`.

### Costs inside the backtest engine

The engine (`harness_core/engine/backtest.py`) applies its own realism
overlay on every run:

- Fees: `fee_rate_taker` (default `0.00055`) and `fee_rate_maker`
  (`0.0002`) on the `BacktestRequest`.
- Funding: enabled by default (`include_funding=True`), accrued per bar held
  at 1 bp per funding interval — a rough historical BTC-perp median, not a
  live rate. Reported as `total_funding_cost_usd` and
  `funding_interval_hours` in the metrics.
- Slippage: resolved in priority order — explicit `slippage_bps` on the
  request, else the market-order node's `slippage_bps` param, else a
  bar-size-aware default `1.5 + 0.6 × sqrt(bar_minutes)` bps per side
  (1m → 2.1, 1h → 6.15, 4h → 10.8, 1d → 24.27). The resolved value and its
  source are reported as `effective_slippage_bps` /
  `effective_slippage_source`. (The calibration table in the function's own
  docstring quotes lower numbers — 1h → 5.0, 1d → 12.0 — but the formula one
  line below it is what actually runs; trust `effective_slippage_bps`.)

## Fill and latency model

Backtests do not fill at the signal bar's close. The engine replaces bar-close
fills with next-bar-open fills (`fill_model: "next_bar_open+1"` in the
metrics): a signal fires at bar close, the order fills at the open of the next
bar. Stop-loss and take-profit exits fill at their trigger level rather than
being latency-shifted. The underlying Nautilus engine is configured with
probabilistic `FillModel` parameters and a `LatencyModel` with a 50 ms base
latency. If a run reports any `fill_model` other than `next_bar_open+1` (or
`+2`), be suspicious of the result.

## Window guardrail

`harness_core/engine/backtest_window.py` clamps very long fine-timeframe
windows: above `MAX_BARS = 12_000` bars, the start date is pulled forward so
the window lands at `TARGET_BARS = 10_000`, keeping the end date anchored.

The clamp only fires when a caller sets `auto_refine=True` on the backtest
request (built for iterative agent loops that multiply compute). Plain
`harness backtest run` honours the exact window you asked for. Every backtest
payload includes a `window_adjustment` block so you can verify nothing was
trimmed:

```json
"window_adjustment": {
  "was_trimmed": false,
  "original_bars": 1086,
  "adjusted_bars": 1086,
  "original_start": "2024-01-01",
  "adjusted_start": "2024-01-01",
  "end_date": "2024-06-30",
  "timeframe": "4h",
  "reason": ""
}
```

## Walk-forward

The harness has two walk-forward shapes. Know which one you are holding.

### Rolling-window evaluation (feeds the gates)

`harness walkforward run` slides a train/test pair across the range
(defaults: 90-day train, 30-day test, 30-day step), runs one backtest per
window side, and aggregates a `WalkForwardReport`
(`harness_core/engine/walkforward/report.py`). It saves
`LATEST_WALK_FORWARD.json` into the workspace — the input the gates consume.

```bash
KVANTS_FORCE_SYNTHETIC=1 harness walkforward run examples/graphs/ema-cross.json \
  --start 2024-01-01 --end 2024-12-31
```

Report fields (top level of the JSON, and of `WalkForwardReport.to_dict()`):

| Field | Meaning |
|---|---|
| `windows[]` | Per-window `train_start/end`, `test_start/end`, `train_sharpe`, `test_sharpe`, `train_trades`, `test_trades`, `train_max_dd`, `test_max_dd`, `test_returns` |
| `mean_oos_sharpe` | Mean Sharpe across test windows |
| `oos_sharpe_std` | Std-dev of test-window Sharpes |
| `is_oos_gap_sharpe` | Mean (train Sharpe − test Sharpe) — the overfitting gap |
| `total_oos_trades` | Sum of test-window trades |
| `stability_score` | Fraction of test windows with Sharpe > 0 |

A real run of the bundled EMA-cross example on 2024 synthetic data produced:
`mean_oos_sharpe: -0.062`, `is_oos_gap_sharpe: 2.461`, `total_oos_trades: 18`,
`stability_score: 0.0` over 9 windows. In-sample Sharpe of 2.4 collapsing to
−0.06 out-of-sample is the textbook overfit signature, and the gates below
reject it. Strategy parameters are not re-fit per window on this path
(evaluation only; re-fitting lives in the sweep-based walk-forward used by
reoptimization).

### Anchored WFE analysis

`harness_core.api.walk_forward` (MCP tool `run_walk_forward`, HTTP
`POST /api/walkforward`) is a different computation: it splits the window into
`n_segments`, uses all prior segments as in-sample and the current segment as
out-of-sample, and reports Walk-Forward Efficiency
(`wfe = mean OOS Sharpe / mean IS Sharpe`) with a verdict: `PASS` at
WFE ≥ 0.5, `WARNING` at 0.3–0.5, `FAIL` below 0.3 (likely overfit).

Known limitation in v0.1.0: the gate functions consume the rolling-window
shape (`{"windows": [...]}`). The anchored analysis returns
`{"segments": [...], "wfe": ...}`. Feeding the anchored dict to the gates
parses as an empty report — every report-based gate fails with
"0 OOS trades across 0 windows" (verified against the code as shipped). When
gating, build the report with `harness walkforward run` or
`harness_core.engine.walkforward`; use the anchored WFE as a separate,
complementary overfit check.

## The gate set

`harness_core/engine/gates/` implements six gates. `gate_all` runs them in
order and emits a `GateReport` (JSON + markdown). Any single failure fails the
report.

| Gate | What it checks | Default threshold | Remediation on failure |
|---|---|---|---|
| `sample-size` | Total OOS trades across walk-forward windows | ≥ 20 trades (`--min-trades`) | Lower entry threshold or lengthen the range to gather more trades |
| `costs` | Average per-trade gross edge vs assumed round-trip cost | edge/cost ≥ 3.0× at 10 bps/trade (`--min-ratio`, `--cost-bps`) | Filter to higher-conviction signals, or lower cost (maker fills, longer holds) |
| `oos-gap` | Mean IS-Sharpe minus OOS-Sharpe across windows | gap ≤ 0.5 (`--max-gap`) | Reduce parameter count, simplify the graph, lengthen training window |
| `lookahead` | Static graph lint for leak patterns: negative `input_offset`, `use_current_close` on entries, `future_*` params | zero violations | Remove the offending params |
| `leverage` | Max graph leverage × worst OOS drawdown | product ≤ 100 (`--cap`) | Reduce leverage or add a regime filter |
| `significance` | Autocorrelation-corrected t-stat on mean OOS return (Newey–West SE) | t ≥ 2.0, needs ≥ 30 OOS observations (`--min-t`) | Returns indistinguishable from noise — find a stronger edge |

Two honesty notes, straight from the code:

- The lookahead gate is a static lint. Its PASS detail says so explicitly:
  it "does NOT prove absence of look-ahead; verify with an
  out-of-sample/forward re-simulation".
- The leverage gate multiplies `test_max_dd` by 100 expecting a fraction, but
  reports produced by `harness walkforward run` already store drawdown in
  percent — so on CLI-produced reports the gate is effectively 100× stricter
  than the nominal cap. As shipped, treat a leverage-gate failure as a strong
  prompt to cut leverage rather than a precisely calibrated bound.

Run all gates against the latest walk-forward report (also writes
`GATE_REPORT.md` into the workspace):

```bash
harness gate all --graph examples/graphs/ema-cross.json
```

Real output for the EMA-cross example above (trimmed):

```json
{
  "strategy_id": "ad-hoc",
  "passed": false,
  "failed_count": 5,
  "results": [
    {"name": "sample-size", "passed": false, "detail": "18 OOS trades across 9 windows (target ≥20)"},
    {"name": "costs", "passed": false, "detail": "Edge/cost ratio 0.15× (avg trade 1.5 bps vs cost 10.0 bps; target ≥3.0×)"},
    {"name": "oos-gap", "passed": false, "detail": "IS-OOS Sharpe gap 2.46 (target ≤0.50); mean OOS Sharpe -0.06"},
    {"name": "lookahead", "passed": true},
    {"name": "leverage", "passed": false, "detail": "leverage 3.0× × max_dd 514.8% = 1544.4 (cap 100)"},
    {"name": "significance", "passed": false, "detail": "t-stat 0.02 (autocorr-corrected, p=0.9847); target t≥2.0 (one-sided, positive edge)"}
  ]
}
```

This is what the gates are for. The example template backtests fine over a
single window and then fails five of six gates. Read failures literally, apply
the attached remediation or reject the candidate, and resist the urge to
loosen thresholds until something passes — the thresholds are arguments
(`GateOnReportRequest`, CLI flags, MCP `run_gates` parameters) precisely so
that an orchestrator can pin them; see [safety.md](safety.md).

Gates are also exposed as the MCP tool `run_gates` (gate names use
underscores there: `sample_size`, `oos_gap`) and as
`POST /api/gates/{name}` on `harness-api`.

A separate module, `harness_core/engine/gates/stock_gates.py`
(`validate_stock_strategy`), holds equity-specific checks: market-session and
adjustment-mode alignment, data coverage, minimum price ($1 block / $5 warn),
average-dollar-volume liquidity ($100k block / $5M warn), shortability,
fractional eligibility, buying power, and PDT status. It is pure — callers
must supply Alpaca instrument/coverage/account metadata — and since the
standalone harness ships no Alpaca fetcher (see the stub note in
[safety.md](safety.md)), it is only useful if you bring your own stock data
and metadata.

## Significance and bootstrap

`harness_core/engine/stats/` provides the statistics behind the significance
gate, usable directly:

- `sharpe_with_ci` — per-period Sharpe with a circular block-bootstrap
  confidence interval; block length chosen by the Politis–White (2004)
  estimator so serial dependence in returns is preserved.
- `t_stat_mean` — t-stat on mean return with Newey–West HAC standard errors
  (autocorrelation-corrected); reports `effective_n`.
- `permutation_test` — sign-flip permutation of returns; reports the real
  Sharpe's percentile against the permuted distribution.

`harness significance-test` runs all three on the latest backtest returns in
the workspace (or `--returns FILE`). Real output for the EMA-cross run:

```bash
harness significance-test
```

```json
{
  "n_returns": 1085,
  "sharpe": 0.0027330102695727215,
  "sharpe_ci_lower": -0.06761143697907565,
  "sharpe_ci_upper": 0.055178460428574105,
  "t_stat": 0.08986173510722856,
  "p_value": 0.9284136892942376,
  "autocorr_corrected": true,
  "effective_n": 1081.1030006054357,
  "permutation": {"real_sharpe": 0.0027330102695727215, "percentile": 0.513, "n_permutations": 1000}
}
```

Read this as: the confidence interval straddles zero and the strategy sits at
the 51st percentile of random sign-flips — indistinguishable from noise.

## Parameter sweeps

`harness_core/engine/sweep.py` runs Bayesian parameter search (Optuna
TPESampler, seeded, with median pruning):

- `discover_tunable_params` walks the compiled IR and collects
  `<node_id>.<param>` entries that carry `sweep_metadata` (min/max/step).
  Graphs without sweep metadata have nothing to tune — a sweep over the
  bundled EMA-cross example completes with `best_params: {}` for exactly this
  reason.
- `run_sweep(compiled, SweepConfig(...))` optimizes `sharpe` / `sortino` /
  `cagr` over a fixed trial budget; trials that produce no trades score 0.
- `persist_sweep` writes `result.json` + `trials.parquet` under
  `data/sweeps/{strategy_id}/{run_id}/` — failed and losing trials included,
  by design (anti-p-hacking: keep the search history).
- `run_formula_sweep` searches integer placeholders in a formula template via
  the formula engine instead of graph params.

A sweep-per-fold walk-forward optimization lives in
`harness_core/engine/walk_forward.py` (`run_walk_forward`,
`param_stability_matrix`, WFE scoring) and is what the learning loop's
reoptimization trigger runs — see [learning-loop.md](learning-loop.md).

Note the naming hazard: the MCP tool `run_backtest_sweep` and
`POST /api/backtest/sweep` are a different, cheaper thing — the same graph
re-run across up to 8 timeframes — not a parameter search.

## Zero-trade diagnosis

A backtest that produces 0 trades is ambiguous: too-tight logic, or a broken
pipeline? The engine records per-bar counters (`entry_diagnostic` in the
metrics) and `harness_core/engine/zero_trade_diagnosis.py` converts them into
a category + plain-English diagnosis, attached to every backtest payload as
`zero_trade_diagnosis`:

| Category | Meaning |
|---|---|
| `no_trades_no_signal` | Entry condition never evaluated True — logic too restrictive |
| `no_trades_warmup_only` | Every bar consumed by indicator warmup — window shorter than the longest indicator period |
| `no_trades_blocked` | Signal fired but sizing/instrument/quantization blocked every entry (per-reason breakdown included) |
| `no_trades_all_rejected` | Orders submitted, venue or risk engine rejected all (margin, min lot) |
| `trades_present` | Nothing to diagnose |
| `trades_present_with_rejections` | Trades happened but some entries were silently rejected — execution-fidelity warning |
| `trades_present_with_exit_rejections` | Reduce-only SL/TP/cleanup orders were rejected after entries filled |
| `no_diagnostic` | Engine didn't emit counters (older run) |

Real example — the bundled graph with its RSI filter raised to an
unreachable level:

```json
{
  "status": "ok",
  "n_trades": 0,
  "zero_trade_diagnosis": {
    "category": "no_trades_no_signal",
    "headline": "Entry condition never fired",
    "detail": "Over 1,061 bars (post-warmup), the entry trigger evaluated True 0 times. Total bars received: 1,086 (warmup consumed 25). ..."
  }
}
```

Note that a run with trades can still carry a warning: the healthy EMA-cross
run above reported `trades_present_with_exit_rejections` (22 trades, 2
rejected exit orders) — worth checking before trusting the exit distribution.

## Interpreting metrics honestly

The backtest payload's `metrics` block is deliberately wide. What to actually
look at:

- Net return after costs (`total_return_pct` already includes fees, slippage,
  funding — check `total_slippage_cost_usd` and `total_funding_cost_usd` to
  see how much cost ate).
- `max_drawdown_pct`, and the leverage/exposure context around it
  (`avg_leverage`, `avg_notional_pct_of_equity`, `max_margin_used_pct`,
  `would_have_liquidated`).
- `sharpe_ratio` together with the bootstrap CI from
  `harness significance-test`, never alone.
- `trade_count` — below ~20–30 trades no other number means much.
- `win_rate` only alongside `avg_win` / `avg_loss` / `profit_factor` (a 27 %
  win rate with 2.5:1 payoff and a 62 % win rate with 0.4:1 payoff can be the
  same strategy).
- `exit_diagnostic` — a strategy that exits 13 times by stop-loss and 6 by
  take-profit is a different animal from one that exits on signal.
- `benchmark_return_pct` / `alpha_pct` — beating cash is not beating the
  asset.
- `data_source` — `synthetic_forced` means the run proves plumbing, not edge.

What not to do:

- Rank candidates by raw Sharpe on one window.
- Trust anything with a single-digit trade count.
- Re-run with different dates until it works, then report the last run.
- Treat a gate PASS as a profit forecast. The gates are a minimum bar, and
  the honest reading of a full pass is: "not yet rejected".

For validating live behaviour against these backtest numbers, continue to
[learning-loop.md](learning-loop.md).
