# Creation gym

The creation gym is the deterministic slice of the harness built for one
question: *can an agent produce robust, defensible strategy candidates under
constraints?* Not "can it find a lucky backtest" — enough mutations against
one historical window always find one. The gym gives an agent a constrained
grammar to author in, a scoring model that rewards robustness over raw Sharpe,
and a planted-edge benchmark with traps that a credulous scorer would fall
for.

Four components, all offline and deterministic:

| Component | CLI | MCP tool | Library |
|---|---|---|---|
| Affordance map | `harness creation affordances` | `creation_affordances` | `harness_core.engine.creation.affordance.build_affordance_map` |
| Recipe compiler | `harness creation compile-recipe` | `creation_compile_recipe` | `harness_core.engine.creation.recipes.compile_recipe` |
| Candidate scorer | `harness creation score` | `creation_score` | `harness_core.engine.creation.scoring.score_candidate` |
| Planted-edge benchmark | `harness creation benchmark` | `creation_benchmark` | `harness_core.engine.creation.benchmark.run_creation_benchmark` |

All four are also lazily re-exported from `harness_core.api`. How to wire an
agent to any of these surfaces is covered in
[docs/building-agents.md](building-agents.md); this doc covers what the
components actually compute.

## Affordances

The affordance map is the node-catalog grammar compressed for a creating
agent: every node type with its input/output handles (and their data types),
parameter specs (defaults, min/max, options), and the full list of
type-compatible edges. An agent that reads this first cannot invent nodes or
wire incompatible handles.

```bash
harness creation affordances
```

Output summarized from a real run (the full payload is large — 71 node
summaries plus 2,522 edge combinations):

```text
schema_version:     creation-affordances-v1
node_count:         71
categories:         condition 9, data 5, execution 2, indicator 31,
                    logic 4, risk 8, signal 8, sizing 4
recipe_safe_nodes:  20
compatible_edges:   2522
```

`recipe_safe_nodes` flags the subset the recipe compiler is allowed to emit:

```text
price-feed, portfolio-state, sma, ema, rsi, bollinger-bands, atr,
threshold-cross, crossover, range-check, confirmation, entry-long,
entry-short, fixed-percentage, volatility-target, stop-loss, take-profit,
trailing-stop, time-exit, market-order
```

Two of those (`volatility-target`, `time-exit`) are reserved by the whitelist
but not yet emitted by any recipe family — the three families below use the
other eighteen.

## Recipes

A recipe is a compact, flat JSON description of one strategy hypothesis. The
compiler expands it into a full validated node graph, so an agent can author
in ~10 fields instead of hand-wiring nodes and edges. Three families exist in
v0.1.0; ready-to-run examples ship in [examples/recipes/](../examples/recipes/).

Compiling one (`harness recipe compile` is an alias):

```bash
harness creation compile-recipe examples/recipes/trend_following.json --out graph.json
```

```json
{
  "valid": true,
  "strategy_id": "creation_recipe",
  "node_count": 10,
  "edge_count": 12,
  "graph": { "...": "full graph JSON, also written to --out" }
}
```

The graph is run through the normal validator and compiler before being
returned — a recipe that compiles is a graph you can backtest immediately.

### Fields common to every family

Every recipe shares the price feed, sizing, stop, and execution scaffold
(field names and defaults read from `harness_core/engine/creation/recipes.py`):

| Field | Default | Notes |
|---|---|---|
| `family` | `"mean_reversion"` | `mean_reversion`, `trend_following`, or `volatility_breakout` |
| `asset` | `"BTC/USDT:USDT"` | price-feed asset |
| `timeframe` | `"1h"` | price-feed timeframe |
| `exchange` | `"okx"` | price-feed exchange |
| `side` | `"long"` | `long` or `short`; anything else is an error |
| `size_pct` | `5` | fixed-percentage position size |
| `leverage` | `1` | |
| `stop_loss_pct` | `3` | fixed-percentage stop-loss distance |
| `slippage_bps` | `5` | market-order slippage assumption |

Every family always includes a stop-loss. Recipes cannot express a strategy
without one.

### `mean_reversion`

RSI crosses an oversold/overbought level; exits via stop-loss and take-profit.
Compiles to 9 nodes / 10 edges.

| Field | Default | Notes |
|---|---|---|
| `rsi_period` | `14` | |
| `direction` | `"crosses_below"` | flips to `"crosses_above"` automatically when `side: "short"` and `direction` is unset |
| `entry_level` | `30` | when direction is `crosses_below`; `70` when `crosses_above` |
| `take_profit_pct` | `6` | |

### `trend_following`

Fast/slow EMA crossover; exits via stop-loss and trailing-stop (no take-profit
— trends are ridden, not capped). Compiles to 10 nodes / 12 edges.

| Field | Default | Notes |
|---|---|---|
| `fast_period` | `12` | |
| `slow_period` | `48` | must differ from `fast_period` (compiler error otherwise) |
| `cross_type` | `"cross_above"` if fast < slow, else `"cross_below"` | |
| `trailing_stop_pct` | `2` | |
| `trailing_activation_pct` | `1` | |

### `volatility_breakout`

Bollinger band width inside a range (compression), confirmed for N bars, then
entry; exits via stop-loss, take-profit, and trailing-stop. Compiles to
11 nodes / 13 edges.

| Field | Default | Notes |
|---|---|---|
| `bb_period` | `20` | |
| `bb_std_dev` | `2.0` | |
| `width_min` | `0.01` | band-width range check, lower bound |
| `width_max` | `999.0` | band-width range check, upper bound |
| `confirmation_bars` | `2` | consecutive bars the condition must hold |
| `take_profit_pct` | `6` | |
| `trailing_stop_pct` | `2` | |
| `trailing_activation_pct` | `1` | |

## Scoring model

`score_candidate` scores creation quality, not raw performance. It takes a
flat metrics dict and returns `score` (0–100), `grade`, per-component points,
and penalties. The weights below are read directly from
`harness_core/engine/creation/scoring.py`; `clamp` bounds a value to [0, 1].

Components (max 100 points total):

| Component | Formula | Max | Full credit at |
|---|---|---|---|
| `oos_sharpe` | `clamp((sharpe + 0.5) / 2.5) * 30` | 30 | OOS Sharpe >= 2.0 (zero at <= -0.5) |
| `walk_forward_efficiency` | `clamp(wfe) * 20` | 20 | WFE >= 1.0 |
| `parameter_stability` | `clamp(stability) * 15` | 15 | 1.0 |
| `factor_residual_alpha` | `clamp(alpha / 0.6) * 10` | 10 | residual alpha >= 0.6 |
| `cost_survival` | `clamp(survival) * 10` | 10 | 1.0 |
| `trade_count_quality` | `clamp(trades / 60) * 10` | 10 | >= 60 trades |
| `simplicity` | `clamp((35 - nodes) / 23) * 5` | 5 | <= 12 nodes (zero at >= 35) |

Penalties (subtracted after summing components; the result is clamped to
[0, 100]):

| Penalty | Trigger | Points |
|---|---|---|
| `low_trade_count` | `trade_count < 20` | -12 |
| `complex_graph` | `node_count > 30` | -8 |
| `cost_fragile` | `cost_survival < 0.35` | -10 |
| `p_hacking_flags` | any flags set | -10 per flag, capped at -30 |
| `walk_forward_fragile` | `wfe < 0.25` | -8 |

Grades: A >= 82, B >= 68, C >= 52, D >= 35, F below.

Note what is *absent*: total return has no weight at all, and raw Sharpe is
capped at 30 of 100 points. A candidate cannot grade well on one lucky
backtest — it needs out-of-sample consistency, cost headroom, enough trades
to be significant, and a small graph.

A real scoring run:

```bash
harness creation score metrics.json
```

with `metrics.json`:

```json
{
  "candidate_id": "tf-12-48-btc-1h",
  "oos_sharpe": 0.9,
  "walk_forward_efficiency": 0.6,
  "parameter_stability": 0.7,
  "factor_residual_alpha": 0.2,
  "cost_survival": 0.8,
  "trade_count": 41,
  "node_count": 10,
  "p_hacking_flags": 0
}
```

returns:

```json
{
  "candidate_id": "tf-12-48-btc-1h",
  "score": 62.47,
  "grade": "C",
  "components": {
    "oos_sharpe": 16.8,
    "walk_forward_efficiency": 12.0,
    "parameter_stability": 10.5,
    "factor_residual_alpha": 3.33,
    "cost_survival": 8.0,
    "trade_count_quality": 6.83,
    "simplicity": 5.0
  },
  "penalties": {}
}
```

A genuinely decent candidate — positive OOS Sharpe, WFE 0.6, survives costs —
grades C. That is calibration, not harshness.

The caller is responsible for the honesty of the inputs: `oos_sharpe` should
come from walk-forward test windows (not the in-sample backtest),
`walk_forward_efficiency` from a real walk-forward run, `cost_survival` from
a cost-stress rerun. Feeding in-sample numbers into an out-of-sample scorer
is the caller p-hacking themselves — use neutral defaults (0.5) for anything
you haven't measured, as [examples/creation_loop.py](../examples/creation_loop.py)
does.

## Benchmark: five planted-edge cases

`run_creation_benchmark` is a deterministic self-test of the scoring model.
Five cases, defined in `harness_core/engine/creation/benchmark.py`: three
planted edges that *should* score well, and two traps that *should not*. Each
case's recipe is compiled through the real recipe compiler (so node/edge
counts are real), but the metrics are planted fixtures — **no backtests run**.
The benchmark tests the scorer's ordering, not the engine.

```bash
harness creation benchmark
```

Real run (scores are deterministic, so yours will match):

| Case | Expected family | Score | Grade | Penalties |
|---|---|---|---|---|
| `planted_momentum` — synthetic trend regime, positive autocorrelation | `trend_following` | 80.70 | B | none |
| `planted_mean_reversion` — synthetic range regime, RSI oversold rebound | `mean_reversion` | 75.53 | B | none |
| `planted_breakout` — volatility expansion after compression | `volatility_breakout` | 68.02 | B | none |
| `cost_trap` — profitable before costs, fails after slippage | `mean_reversion` | 38.82 | D | `cost_fragile` -10 |
| `random_walk_control` — pure noise; must not be over-scored | none | 9.47 | F | `p_hacking_flags` -10, `walk_forward_fragile` -8 |

The pass criterion for the *harness* is that all three planted edges rank
above both traps — which they do. Note the ceiling: even the best planted
edge grades B, not A. If your agent's candidates routinely score above the
planted-edge cases on real backtests, suspect the metrics being fed to the
scorer before celebrating.

Use the benchmark as a fixed reference frame for agent evaluation: an agent
whose real candidates cluster near `random_walk_control` is producing noise;
one that keeps surfacing `cost_trap`-shaped candidates is ignoring costs.

## A full budgeted run

[examples/creation_loop.py](../examples/creation_loop.py) implements the whole
loop in ~200 lines of pure library calls: affordances, 9 candidates (3 family
seeds + 2 single-param mutations each), compile, validate, quick backtest,
walk-forward for the top 2, score, and a lineage report that records every
rejection. Run it offline:

```bash
KVANTS_FORCE_SYNTHETIC=1 python examples/creation_loop.py
```

Real run (budget: 9 candidates, window 2024-01-01 to 2024-03-31, synthetic
data, accept threshold score >= 40):

| Candidate | Mutation | Trades | Score | Outcome |
|---|---|---|---|---|
| `mean_reversion-seed` | seed | 25 | 71.67 | accepted — winner (grade B, Sharpe 2.86) |
| `volatility_breakout-seed` | seed | 70 | 53.60 | accepted |
| `volatility_breakout-confirmation_bars-1` | threshold shift | 70 | 51.91 | accepted |
| `volatility_breakout-bb_period-30` | period shift | 70 | 51.24 | accepted |
| `mean_reversion-rsi_period-21` | period shift | 4 | 27.96 | rejected: low score |
| `mean_reversion-entry_level-25` | threshold shift | 6 | 20.29 | rejected: low score |
| `trend_following-fast_period-9` | period shift | 7 | 16.67 | rejected: low score |
| `trend_following-slow_period-60` | period shift | 7 | 16.67 | rejected: low score |
| `trend_following-seed` | seed | 4 | 16.17 | rejected: low score |

Five of nine rejected, and the report says why for each. That ratio is the
point — a creation run that accepts everything is measuring nothing. (These
are synthetic-data scores over one quarter; the winner here is a demo
artifact, not a tradeable result.)

## Mutation operators

When iterating on a surviving candidate, mutate one dimension at a time so
the lineage stays auditable.

Good first operators:

- Indicator period shift (`rsi_period`, `fast_period`, `bb_period`).
- Threshold shift (`entry_level`, `width_min`).
- Side flip (`side: long` -> `short`).
- Add or remove one confirmation (`confirmation_bars`).
- Stop / take-profit / trailing-activation distance adjustment.
- Size percentage adjustment.

Operators that corrupt the run:

- Adding many indicators at once.
- Increasing leverage to rescue a weak edge.
- Optimizing on raw return.
- Deleting risk controls.
- Changing the hypothesis after seeing results (that is a new candidate —
  record it as one).

## What the gym does not do yet

Named plainly so you don't build on air:

- **No persistent lineage store.** Candidate ancestry, rejection reasons, and
  score history live only in whatever your agent emits (the example loop
  prints them as JSON). Nothing in the harness records them for you.
- **No tournament runner.** There is no built-in budget enforcer that runs N
  candidates and stops; the budget contract in
  [docs/building-agents.md](building-agents.md) is enforced by your agent's
  instructions, not by code.
- **Three families only.** Carry/funding, regime-filtered trend, event
  blackout, and cross-asset lead-lag strategies cannot be expressed as
  recipes yet — they require hand-built graphs via the catalog and
  `add_node`/`wire_nodes` (or graph JSON).
- **Benchmark metrics are fixtures.** The benchmark validates the scorer, not
  the backtest engine. Engine-level evaluation needs real (or forced
  synthetic) backtests, walk-forwards, and gates — the harden sequence in
  [docs/building-agents.md](building-agents.md).
