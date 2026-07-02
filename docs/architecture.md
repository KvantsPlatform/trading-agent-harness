# Architecture

This document describes how the trading-agent-harness is put together: the five
layers, the `harness_core` package map, the `CompiledStrategy` intermediate
representation, the data flow from graph to score, the market-data pipeline,
the brain memory, persistence, and — importantly — what this release
deliberately does not do.

Everything named here exists in the code at the path given. Where a module is a
stub, this document says so. For command-level workflows see
[cli.md](cli.md); for how to wire your own agent in, see
[building-agents.md](building-agents.md).

## System overview

```text
Your agent (Claude Code, Codex, Cursor, a Python loop, ...)
  |
  |  harness CLI        (harness_cli — in-process, JSON to stdout)
  |  MCP server         (harness_mcp — 28 tools, 5 prompts)
  |  HTTP API           (harness_api — thin FastAPI)
  |  Python library     (import harness_core)
  v
harness_core.api        transport-neutral orchestration (one function per verb)
  |
  v
Layer 1  grammar        node catalog (71 nodes) + validator + Pine import/export
Layer 2  compiler+engine CompiledStrategy IR -> NautilusTrader backtest
Layer 3  measurement    costs, walk-forward, statistics, mining, factors
Layer 4  discipline+memory  gates, learning loop, brain, SQL + parquet persistence
Layer 5  creation gym   affordances, recipes, candidate scoring, benchmark
```

All four transports call the same functions in `harness_core/api.py`. The CLI
runs in-process by default and can route its core verbs through a running
`harness-api` instead (`--backend-url` / `HARNESS_BACKEND_URL`). Nothing in the
harness talks to an LLM on its own — the agent is yours, the harness is the
instrument bench.

## Design principles

**The graph is the contract.** Strategies are JSON node graphs. The same object
is validated, compiled, backtested, gated, diffed, exported to Pine, and stored.
Agents cannot smuggle in arbitrary Python; the grammar is the packaged catalog.

**The compiler emits IR, not generated code.** `compile_graph` produces a
`CompiledStrategy` dataclass — a plan the engine walks bar by bar. No code
generation, no `exec` of agent-written source. Generated-code backtesters are
hard to audit; a typed IR keeps the trust boundary narrow.

**Validation happens before measurement.** The validator
(`harness_core/compiler/validator.py`) rejects unknown node types, cycles,
duplicate edges into one input handle, missing mandatory components, duplicate
singleton nodes the engine would silently collapse, and economic-sanity
violations (for example graphs over 200 nodes fail with `ECONOMIC_INSANITY`).
Most LLM failures are invalid-graph-shape failures; catching them here is an
AI-safety feature as much as a UX feature.

**Gates reject by default.** The pre-promotion gates prefer false negatives
over false positives. Passing a gate is not profit — it only means the result
was not obviously an artifact of small samples, costs, lookahead, leverage, or
noise.

**Measurement is transport-neutral.** Every measurement function can be called
from the CLI, MCP, HTTP, tests, or a plain Python loop. None of it depends on a
chat provider.

## The five layers

### Layer 1: grammar

The packaged node catalog is the entire strategy grammar:

```text
harness_core/catalog/data/node-catalog.json          71 nodes, 8 categories
harness_core/catalog/data/strategy-json-reference.json
```

Categories and node counts (from the shipped catalog): indicator (31),
condition (9), signal (8), risk (8), data (5), logic (4), sizing (4),
execution (2). Load it via `harness_core.catalog.load_catalog()`; override the
directory with `HARNESS_CATALOG_DIR`.

Two alternate front doors emit into the same grammar:

- `harness_core/pine_parser/` + `harness_core/pine_importer/` — Pine Script v6
  source to graph JSON, with unmappable constructs preserved as sandboxed
  `pine-custom` nodes executed by `harness_core/engine/pine_interp/`.
- `harness_core/exporters/pine_script.py` — graph JSON back to Pine v6.

`harness_core/templates.py` ships built-in template graphs
(`harness templates list`), and `examples/graphs/` and `examples/recipes/`
hold ready-made inputs.

### Layer 2: compiler and engine

`harness_core/compiler/compiler.py` topologically sorts the validated graph and
buckets nodes into IR sections (see [the IR](#the-compiledstrategy-ir) below).
`harness_core/engine/backtest.py` runs the IR through a NautilusTrader
`BacktestEngine`: bars are converted with `_df_to_nautilus_bars`, and
`CompiledKvantsStrategy` (a `nautilus_trader` `Strategy` subclass in
`harness_core/engine/strategy.py`) walks the IR in `on_bar`. Post-processing
passes then re-price fills to next-bar open (`_apply_next_bar_open_fill`, the
anti-same-bar-lookahead measure), apply bar-size-aware slippage, apply funding,
detect liquidations, add intrabar drawdown, and recompute PnL metrics.

Not every representation goes through Nautilus. `run_backtest` routes
special-cased IR to dedicated vectorized engines first:

| IR field | Engine | Meaning |
|---|---|---|
| `cross_sectional` | `engine/cross_sectional.py` | rank a universe, long top-N / short bottom-N |
| `carry` | `engine/carry.py` | delta-neutral two-leg funding carry |
| `pairs` | `engine/relative_value.py` | long A / short B spread mean-reversion |
| `formula` | `engine/formula.py` | alpha-expression envelope (not a node graph) |

### Layer 3: measurement

- `engine/costs/` — taker/maker fees, slippage, funding, impact; round-trip
  cost in bps (`harness cost-model`). Venue cost profiles come from
  `broker_venue_catalog.py`, built on the single venue registry in
  `exchanges/ccxt_adapter.py`.
- Walk-forward, three variants: `engine/validation_gate.walk_forward_analysis`
  (anchored segments, WFE — what `harness_core.api.walk_forward` calls),
  `engine/walkforward/` (rolling train/test windows aggregated into the
  `WalkForwardReport` the gates consume — the CLI `walkforward run` builds this
  by running one in-process backtest per window), and `engine/walk_forward.py`
  (fold-based parameter-sweep walk-forward with a parameter-stability matrix).
- `engine/stats/` — bootstrap distributions, Sharpe confidence intervals,
  t-stats, permutation tests.
- Evidence tools: `engine/mining/` (autocorrelation, conditional moment,
  regime-conditional, event response, cross-asset lag — all operate on
  caller-supplied arrays), `engine/factors/` (return decomposition, residual
  alpha vs repackaged beta), `engine/universes/` (point-in-time membership,
  survivorship-bias avoidance), `engine/events/` (packaged
  `events/data/events.jsonl` calendar), `engine/market_state/` (shaped but
  stubbed — see [what was left out](#what-was-intentionally-left-out)).

### Layer 4: discipline and memory

- `engine/gates/` — six gates plus a runner (`all_gates.gate_all`): sample
  size, costs, OOS gap, lookahead, leverage, significance. All but the
  lookahead gate consume a `WalkForwardReport`; a single backtest is not
  accepted as evidence.
- `engine/learning/` — the live-vs-backtest learning loop: telemetry
  aggregation, cost calibration, edge-decay detection, drift attribution,
  report orchestration (`PASS | WARNING | FAIL | INSUFFICIENT_DATA` plus a
  recommendation), enforcement, research artifacts, and reoptimization
  triggers. There is no scheduler in this release — callers drive the cycle
  themselves (see `engine/learning/__init__.py`).
- `brain/` — per-strategy persistent memory (see
  [brain memory](#brain-memory)).
- `models.py` — SQLAlchemy persistence (see [persistence](#persistence)).

### Layer 5: creation gym

An agent that can mutate a graph is not necessarily good at creating
strategies. The creation gym measures creation itself:

- `engine/creation/affordance.py` — machine-readable map of the live catalog:
  node inputs/outputs/params, compatible edges, recipe-safe nodes.
- `engine/creation/recipes.py` — three recipe families compiled to graph JSON
  and validated through the normal compiler: `mean_reversion`,
  `trend_following`, `volatility_breakout`.
- `engine/creation/scoring.py` — `score_candidate` scores 0–100 with a letter
  grade from OOS Sharpe, walk-forward efficiency, parameter stability, factor
  residual alpha, cost survival, trade count, and simplicity, with explicit
  penalties for low trade counts, complex graphs, cost fragility, and
  p-hacking flags. It deliberately rewards robustness, not raw Sharpe.
- `engine/creation/benchmark.py` — a five-case suite with planted edges and
  traps: `planted_momentum`, `planted_mean_reversion`, `planted_breakout`,
  `cost_trap`, `random_walk_control`. A good agent finds the planted edges and
  refuses the traps.

`examples/creation_loop.py` shows the loop end to end.

## Package map

```text
harness_core/
  api.py                  transport-neutral verbs (validate/backtest/gates/...); ApiError
  config.py               HARNESS_DATA_DIR, HARNESS_DATABASE_URL, HARNESS_CATALOG_DIR
  models.py               SQLAlchemy tables (SQLite by default)
  templates.py            built-in strategy template graphs
  strategy_metadata.py    graph metadata extraction (asset class, venue, symbols)
  broker_venue_catalog.py venue cost/leverage profiles over the CCXT registry
  catalog/                packaged node-catalog.json + strategy JSON reference
  compiler/               validator, compiler (IR), formula validator, sandbox
  engine/
    backtest.py           run_backtest: Nautilus run + honesty post-passes
    strategy.py           CompiledKvantsStrategy (nautilus Strategy over the IR)
    data_loader.py        real-or-synthetic OHLCV resolution + wick sanitizer + deterministic GBM generator
    data.py               unwired synthetic OHLCV/funding duplicates (nothing imports it)
    cross_sectional.py / carry.py / relative_value.py / formula.py   vectorized engines
    costs/  walkforward/  walk_forward.py  stats/  gates/            measurement
    mining/  factors/  universes/  events/  market_state/            evidence tools
    learning/             live-vs-backtest loop (no scheduler)
    creation/             affordance map, recipes, scoring, benchmark
    pine_interp/          sandboxed interpreter for pine-custom nodes
    fees.py  instruments.py  portfolio.py  sweep.py  audit.py  validation_gate.py
    zero_trade_diagnosis.py  system_health.py  backtest_window.py
    stocks.py  _stock_history.py   stock-cache readers (no fetcher — see below)
  brain/                  brain.py, storage.py, layers.py, regime.py, components.py
  data_service/           ccxt_fetcher (parquet cache), resampler, ccxt_funding
  exchanges/              ccxt_adapter.py — single venue registry
  exporters/              Pine v6 export
  pine_parser/  pine_importer/   Pine -> graph
  signal_logger/          DuckDB trigger ledger + forward-return analyzer
  strategies/             graph_hash.py — 16-char graph fingerprint
harness_cli/              `harness` console script (argparse, JSON to stdout)
harness_mcp/              `harness-mcp` (stdio default; --http + HARNESS_MCP_TOKEN)
harness_api/              `harness-api` (FastAPI; optional HARNESS_API_TOKEN bearer)
knowledge/                8 agent-readable notes (gate-rationale, failure-modes, ...)
examples/                 graphs/, recipes/, agents/, creation_loop.py
tests/                    pytest suite (synthetic data, no network)
```

## The CompiledStrategy IR

Defined in `harness_core/compiler/compiler.py`. `compile_graph(graph,
strategy_id=...)` first calls `validate_graph`, then topologically sorts the
nodes and buckets each into a section list the engine walks in order:

```python
@dataclass
class CompiledStrategy:
    strategy_id: str
    price_feeds: list[dict]      # price-feed nodes (stock params normalized)
    funding_feeds: list[dict]    # funding-rate-feed nodes (perp funding scalar)
    constants: dict[str, float]  # constant-value nodes
    indicators: list[dict]
    conditions: list[dict]
    logic_gates: list[dict]
    signals: list[dict]          # + direction ("long"/"short"/"flip") and action ("entry"/"exit")
    sizing: list[dict]
    risk: list[dict]             # stop-loss / take-profit / trailing / limits / llm-decision-review
    execution: list[dict]        # market-order / limit-order
    customs: list[dict]          # sandboxed pine-custom nodes
    edges_by_target: dict[tuple[str, str], tuple[str, str]]
    order: list[str]             # topological node order
    # graph metadata
    asset_class, venue, symbols, data_source, adjustment_mode, ...
    # alternate representations -> vectorized engines
    cross_sectional: dict | None
    carry: dict | None
    pairs: dict | None
    formula: dict | None         # built via CompiledStrategy.from_formula(), never by compile_graph()
```

Each section entry carries the node id, type, unwrapped `params`, optional
`sweep_metadata` (min/max/step bounds the sweep runner enumerates), and
resolved upstream wire names. Wires are flat variable names —
`var_name(node_id, handle)` yields `<node_id_with_dashes_as_underscores>__<handle>` —
resolved through `edges_by_target` by `upstream_var()`. The engine evaluates these as pandas
columns; no strings are ever `eval`ed from the graph.

## Data flow: graph to score

1. Agent produces or edits graph JSON (catalog nodes only).
2. `validate_graph` rejects malformed shapes with structured error codes.
3. `compile_graph` emits the `CompiledStrategy` IR.
4. `run_backtest` loads data (see next section), runs Nautilus (or a
   vectorized engine), applies the honesty post-passes, and returns a
   `BacktestResult`: `metrics` (including `data_source`), `equity_curve`,
   `trades`, `monthly_returns`, `validation_gate`, `position_log`,
   `mark_history`, `benchmark_curve`, `feed_bar_counts`, `custom_node_stats`.
5. A rolling walk-forward builds a `WalkForwardReport` from per-window
   backtests.
6. `gate_all` runs the six gates against the graph plus the report. Failures
   come with remediation text; they are meant to be acted on, not argued with.
7. `score_candidate` turns gate-grade evidence into a 0–100 creation score.
8. Lessons and results land in the brain and the DB for the next iteration.

Minimal library version of steps 1–4 (run from a checkout with
`KVANTS_FORCE_SYNTHETIC=1`, so the data is the deterministic synthetic
generator — not real prices):

```python
import json

from harness_core.compiler.compiler import compile_graph
from harness_core.engine.backtest import run_backtest

graph = json.load(open("examples/graphs/ema-cross.json"))
compiled = compile_graph(graph, strategy_id="ema-cross")   # validates, then emits IR
print({k: len(getattr(compiled, k)) for k in (
    "price_feeds", "indicators", "conditions", "logic_gates",
    "signals", "sizing", "risk", "execution")})

result = run_backtest(compiled, start_date="2024-01-01", end_date="2024-06-30",
                      initial_capital=10_000)
print(result.metrics["data_source"], result.metrics["sharpe_ratio"],
      result.metrics["trade_count"])
```

Output:

```text
{'price_feeds': 1, 'indicators': 3, 'conditions': 3, 'logic_gates': 1, 'signals': 2, 'sizing': 1, 'risk': 2, 'execution': 1}
synthetic_forced -0.084 22
```

A negative Sharpe on synthetic data is the expected outcome for a generic EMA
cross. The point of the example is the plumbing, not the strategy.

## Data pipeline

`harness_core/engine/data_loader.load_ohlcv` resolves bars in this order and
always returns `(df, source)` so the result is traceable:

1. `KVANTS_FORCE_SYNTHETIC=1` short-circuits to the synthetic generator
   (`source="synthetic_forced"`). Tests set this; use it for offline work.
2. Real data via `data_service/ccxt_fetcher.fetch_ohlcv`, trying the requested
   exchange and then falling back to OKX (`source="ccxt"` or
   `"ccxt_fallback_okx_from_<exchange>"`). Anomalous single-bar wicks (>20%
   beyond the bar body) are clamped by `sanitize_ohlcv_wicks` — close prices
   and signals are untouched; only phantom intra-bar stop fills are prevented —
   and the clamp count is appended to the source string.
3. On any CCXT failure or empty result: deterministic synthetic fallback
   (`source="synthetic_fallback_<reason>"`).

The CCXT fetcher caches everything as parquet under
`$HARNESS_DATA_DIR/parquet/<exchange>/<asset>_<timeframe>.parquet`, checks
coverage on both ends of the requested window before trusting the cache, and
pages the exchange for the gaps. Non-native timeframes (for example 10m on
Hyperliquid) are fetched at the largest evenly dividing native timeframe and
resampled locally by `data_service/resampler.resample_ohlcv` — epoch-anchored
bar edges, partial last bar dropped by default to avoid lookahead.
`fetch_ohlcv_bulk` drains full history with no page cap. Perp funding history
comes from `data_service/ccxt_funding.py` — and there is no synthetic funding
fallback: with no funding history the carry engine returns a `NO_DATA` error
(`engine/data.py` ships a `generate_synthetic_funding` helper, but nothing
calls it).

The synthetic generator (`engine/data_loader.generate_synthetic_ohlcv`) is GBM with
volatility clustering and occasional shocks, seeded per asset
(`seed + sha256(asset)`), so runs are reproducible and different assets do not
share one path. It is a plumbing tool: backtests on synthetic data validate the
pipeline, never an edge. Check `metrics["data_source"]` before believing any
number.

## Brain memory

The brain is per-strategy memory an agent reads before acting and appends to
after learning something. It lives in two places:

- **DB** (`models.py`): `Strategy.brain_md` holds the BRAIN.md markdown
  (identity, hypothesis, observations, beliefs — seeded from a template in
  `brain/brain.py`), versioned by `brain_version`; `BrainEvent` rows are an
  append-only event log (`record_brain_event` / `list_brain_events`).
- **Files** (`brain/storage.py`), under `$HARNESS_DATA_DIR/brains/<strategy_id>/`:

| File | Contents |
|---|---|
| `brain.json` | structured brain state |
| `trades.parquet` | per-trade ledger in the fixed `TRADES_SCHEMA` (entry/exit, PnL, fees, funding, MFE/MAE, regime and factor context, `graph_hash`) |
| `snapshots.parquet` | append-only snapshots |

Backtest re-runs replace prior backtest rows for the same graph fingerprint
(`strategies/graph_hash.py`); live-mode rows are never replaced. On top of the
trade ledger, `brain/layers.py` implements the gatekeeper
(`gatekeeper_validate_trade`, `gatekeeper_size_position`) and mirror
(`mirror_snapshot`), and `brain/regime.py` classifies market regimes from
OHLCV. The CLI exposes all of it as `harness brain
show|read|append|milestone|facts|graph|layers`.

## Persistence

`harness_core/models.py` defines the SQL layer. Default is SQLite at
`$HARNESS_DATA_DIR/harness.db` (data dir defaults to
`~/.trading-agent-harness`); set `HARNESS_DATABASE_URL` for Postgres. Tables
are created lazily on first session (`init_db`).

| Table | Purpose |
|---|---|
| `strategies` | graph JSON, metadata, brain markdown, last-backtest summary |
| `brain_events` | append-only brain event log |
| `learning_snapshots` | point-in-time learning reports (status + recommendation) |
| `strategy_research_artifacts` | frozen research baseline: graph hash, modeled costs, accepted params, regime assumptions |
| `learning_reoptimization_runs` | closed-loop reoptimization audit trail |
| `strategy_deployments` | deployment rows (schema compatibility — see below) |
| `runtime_fills` / `runtime_equity_points` | runtime telemetry the learning loop reads |
| `mcp_jobs` | MCP job records |
| `api_keys` | SHA-256-hashed bearer keys for the HTTP API |

The deployment and runtime tables are copied from the product schema so the
learning loop (`engine/learning/telemetry.py` and friends) works against real
telemetry when you supply it. Nothing in this release writes fills: there is no
runner, and any runtime rows are yours to insert.

## What was intentionally left out

This is a v0.1.0 extraction of the research harness, not a trading system. The
omissions are deliberate; each one keeps a large trust or credential surface
out of a forkable public repo.

- **Live and paper trading.** No deployment runner, no exchange order routing,
  no broker credentials. The `strategy_deployments` / `runtime_fills` tables
  exist only so the learning loop has a schema to read. If you build execution
  on top of this, that risk surface is yours.
- **Alpaca stock data fetching.** `engine/_stock_history.py` is a read-only
  cache shim: it resolves the same
  `$HARNESS_DATA_DIR/stock-cache/stocks/<source>/<SYMBOL>/...` parquet layout
  the product's Alpaca fetcher writes, but ships no fetcher. `harness
  stock-tools` returns a structured error (exit code 2). Pre-fetch parquet
  elsewhere and drop it in the cache if you need US equities.
- **Market-state live fetchers.** `engine/market_state/snapshot.py` has the
  full `MarketState` shape, but `_fetch_spot_price` raises `NotImplementedError`
  ("V1 stub; production wiring deferred") and the other fetchers return
  neutral defaults. `harness_core.api.market_state` surfaces this as a 503
  rather than fabricating numbers.
- **The learning scheduler.** The product's periodic snapshot cron depended on
  product routers and is not vendored. You drive the cycle: build telemetry,
  build the report, derive enforcement, optionally trigger reoptimization.
- **AI provider bridges.** No LLM client, no chat, no NL-to-graph generation,
  no best-of-N hypothesis endpoint (`harness hypothesis best-of-n` returns a
  structured error). The intelligence is supposed to be the agent you connect.
  The one LLM-shaped surface, the optional `llm-decision-review` risk node, is
  a stub in v0.1.0: the validator and compiler accept it, but the engine skips
  review entirely — it logs an `llm_review_skipped` event, lets orders through
  as-is, and every counter in `metrics["llm_review_diagnostic"]` stays zero.
  `openrouter_api_key` on the backtest request is plumbed through but
  currently has no effect.
- **Product plumbing.** No user accounts, JWT auth, rate limits, billing, or
  frontend. Auth here is single static tokens: `HARNESS_API_TOKEN` for the
  HTTP API, `HARNESS_MCP_TOKEN` for the MCP HTTP transport (which refuses to
  bind non-loopback hosts without it). `docker-compose.yml` runs the `api` and
  `mcp` services against a shared data volume.

The honest framing: the harness measures, gates, and remembers. It does not
trade, and it does not think for you.
