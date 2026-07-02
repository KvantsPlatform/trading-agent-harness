# Getting started

This walkthrough takes you from a clean checkout to a validated strategy graph,
a synthetic backtest, a real-data backtest, the creation benchmark, the test
suite, and the Docker services. Every command below was run against v0.1.0;
outputs are real (trimmed where noted).

Two things to keep in mind before you start:

- This release is a research harness. There is no live trading in v0.1.0 —
  nothing here places orders.
- The harness is built to be skeptical. Expect losing backtests, expect gates
  to reject strategies, and treat a green result as "not yet disproven", not
  as profit.

## Prerequisites

- Python 3.12 or newer (`nautilus_trader`, the backtest substrate, requires it)
- git
- Docker with Compose (optional, only for the containerized services)

## Install

```bash
git clone https://github.com/KvantsPlatform/trading-agent-harness.git
cd trading-agent-harness
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

All dependencies, including `nautilus_trader`, are declared in
`pyproject.toml`. The install puts three console scripts on your PATH:

| Script | What it is |
| --- | --- |
| `harness` | agent-facing CLI (this walkthrough) |
| `harness-mcp` | MCP server, stdio by default, `--http` for streamable HTTP |
| `harness-api` | thin FastAPI service over the same core |

If you prefer running straight from the checkout without installing, every
`harness ...` command below also works as:

```bash
PYTHONPATH=. python -m harness_cli.main ...
```

## Pick a workspace

CLI verbs that operate on "the current graph" resolve a workspace directory —
`HARNESS_WORKSPACE` if set, otherwise the current working directory — and
read/write files like `current_graph.json`, `latest_backtest.json`, and
`GATE_REPORT.md` there. For this walkthrough, point the workspace at a scratch
directory so run artifacts don't land in the repo:

```bash
mkdir -p /tmp/quickstart
export HARNESS_WORKSPACE=/tmp/quickstart
```

Every graph verb also accepts an explicit `--graph PATH` (or a positional
path), so a workspace is a convenience, not a requirement. Data caches and the
harness database live elsewhere, under `HARNESS_DATA_DIR` (default
`~/.trading-agent-harness`) — see [configuration.md](configuration.md).

## First look at the catalog

Strategies are node graphs. The building blocks live in a packaged catalog of
71 node types across 8 categories (data, indicator, condition, logic, signal,
sizing, risk, execution):

```bash
harness catalog list
```

```json
{
  "count": 71,
  "nodes": [
    {
      "type": "price-feed",
      "category": "data",
      "label": "Price Feed",
      "tier": "mvp",
      "n_inputs": 0,
      "n_outputs": 1,
      "n_params": 3
    },
    ...
```

Inspect one node's full spec (inputs, outputs, parameter ranges):

```bash
harness catalog show rsi
```

```json
{
  "type": "rsi",
  "category": "indicator",
  "label": "RSI",
  ...
  "params": {
    "period": { "type": "number", "default": 14, "min": 2, "max": 100 },
    "source_field": { "type": "select", "default": "close", "options": ["close", "open", "high", "low"] }
  }
}
```

## Compile a recipe into a graph

You can author graphs node-by-node, but the fastest way to a complete, valid
strategy is a recipe: a compact JSON description of a known strategy family
that the harness expands into a full graph. Three examples ship in
`examples/recipes/` (`mean_reversion.json`, `trend_following.json`,
`volatility_breakout.json`).

```bash
harness creation compile-recipe examples/recipes/mean_reversion.json --out /tmp/quickstart/graph.json
```

```json
{
  "valid": true,
  "strategy_id": "creation_recipe",
  "node_count": 9,
  "edge_count": 10,
  "graph": { ... }
}
```

The mean-reversion recipe becomes a 9-node graph: BTC/USDT perp price feed
(1h, OKX), RSI(14) crossing below 30, long entry, 5% position sizing, a 3%
stop-loss and 6% take-profit, with 5 bps slippage assumed.

## Validate

```bash
harness graph validate /tmp/quickstart/graph.json
```

```json
{
  "valid": true,
  "n_nodes": 9,
  "n_edges": 10,
  "warnings": []
}
```

Validation is a compile check: unknown node types, bad wiring, missing
required nodes, and out-of-range params fail here with exit code 1. A valid
graph tells you nothing about whether the strategy is any good.

## Run a synthetic backtest

`KVANTS_FORCE_SYNTHETIC=1` makes the data loader skip exchanges entirely and
generate deterministic, seeded GBM price series. Use it to test plumbing
offline and to get reproducible runs; the numbers it produces are not evidence
about markets.

```bash
KVANTS_FORCE_SYNTHETIC=1 harness backtest run /tmp/quickstart/graph.json \
  --start 2025-01-01 --end 2025-06-01
```

Trimmed output:

```json
{
  "status": "ok",
  "metrics": {
    "total_return_pct": -0.587,
    "final_equity": 9941.34,
    "sharpe_ratio": -0.752,
    "max_drawdown_pct": 1.53,
    "win_rate": 33.33,
    "trade_count": 33,
    "profit_factor": 0.83,
    "data_source": "synthetic_forced",
    "fill_model": "next_bar_open+1",
    ...
  },
  "n_trades": 33,
  "saved": "/tmp/quickstart/latest_backtest.json"
}
```

Yes, it lost money. Most strategies do; the harness will not hide that.

## Run a real-data backtest

Drop the env var and the loader fetches real OHLCV over CCXT public endpoints
from the exchange named in the graph's price feed (OKX here), caching bars as
parquet under `HARNESS_DATA_DIR`:

```bash
harness backtest run /tmp/quickstart/graph.json --start 2025-01-01 --end 2025-06-01
```

Trimmed output:

```json
{
  "status": "ok",
  "metrics": {
    "total_return_pct": 0.682,
    "final_equity": 10068.21,
    "sharpe_ratio": 0.962,
    "sortino_ratio": 4.589,
    "max_drawdown_pct": 0.836,
    "win_rate": 42.31,
    "trade_count": 26,
    "profit_factor": 1.298,
    "data_source": "ccxt",
    "benchmark_return_pct": 10.758,
    "alpha_pct": -10.076,
    ...
  }
}
```

Always check `metrics.data_source`. If the exchange fetch fails (geo-block,
rate limit, no network), the loader falls back to synthetic data and labels
the run `synthetic_fallback_*` — a backtest on fallback data is a plumbing
test, not a result. No API keys are needed for historical data; these are
public endpoints.

## Read the metrics honestly

The full payload (persisted to `<workspace>/latest_backtest.json`) carries
more than headline numbers. The ones worth reading first:

- `total_return_pct`, `sharpe_ratio`, `max_drawdown_pct`, `win_rate`,
  `trade_count`, `profit_factor` — the usual suspects. 26 trades is a small
  sample; the default sample-size gate wants at least 20 out-of-sample trades
  and that is a floor, not a target.
- `benchmark_return_pct` / `alpha_pct` — the same window's buy-and-hold. In
  the real run above the strategy made +0.68% while just holding BTC made
  +10.76%: `alpha_pct` is −10.08. A positive return that underperforms the
  benchmark is not an edge.
- `data_source` — `ccxt` (real), `synthetic_forced`, or a
  `synthetic_fallback_*` / `ccxt_fallback_*` reason string.
- `fill_model: "next_bar_open+1"` — signals computed on a closed bar fill at
  the next bar's open. Slippage (`effective_slippage_bps`) and funding costs
  are charged; `total_slippage_cost_usd` and `total_funding_cost_usd` show
  what they took.
- `entry_diagnostic` / `exit_diagnostic` — how many signals fired, what
  blocked entries, and how positions actually closed (in the synthetic run:
  22 stop-losses vs 11 take-profits — the stop did most of the exiting).
- `zero_trade_diagnosis` — when a backtest produces zero trades, this names
  the most likely reason instead of leaving you to guess.

A single backtest — even on real data — is the weakest form of evidence the
harness produces. Before trusting anything, run `harness walkforward run`
(rolling out-of-sample windows) and `harness gate all` (sample size, costs,
in/out-of-sample gap, lookahead, leverage, significance). Gates are designed
to reject; a strategy that passes has merely not failed yet. That loop is
covered in [backtesting-and-gates.md](backtesting-and-gates.md).

## Run the creation benchmark

The benchmark is a deterministic gym: five synthetic cases with planted
(known) edges — momentum, mean reversion, volatility breakout — plus a cost
trap and a random-walk control. It exists to measure whether an agent (or a
change to the harness) can find real edges and, just as importantly, refuse
fake ones:

```bash
harness creation benchmark
```

Trimmed output:

```json
{
  "suite": "planted_edges_v1",
  "case_count": 5,
  "cases": [
    { "case_id": "planted_momentum",       "score": 80.7,  "grade": "B", "penalties": {} },
    { "case_id": "planted_mean_reversion", "score": 75.53, "grade": "B", "penalties": {} },
    { "case_id": "planted_breakout",       "score": 68.02, "grade": "B", "penalties": {} },
    { "case_id": "cost_trap",              "score": 38.82, "grade": "D", "penalties": { "cost_fragile": 10.0 } },
    { "case_id": "random_walk_control",    "score": 9.47,  "grade": "F", "penalties": { "p_hacking_flags": 10.0, "walk_forward_fragile": 8.0 } }
  ]
}
```

The shape to want: real planted edges score B-range, the cost trap gets
penalized, and the random walk fails. A harness change (or agent) that starts
grading the random-walk control higher is broken, whatever else improved.

## Run the test suite

```bash
pytest
```

```text
232 passed, 6 warnings in 48.49s
```

The suite is self-contained: `tests/conftest.py` redirects `HARNESS_DATA_DIR`
and `HARNESS_DATABASE_URL` into a session temp directory and defaults
`KVANTS_FORCE_SYNTHETIC=1`, so no network and no writes to your real data dir.

## Docker compose

`docker-compose.yml` runs two services from the same image, sharing one data
volume (`harness-data`, mounted at `/data`):

- `api` — `harness-api` on port 8000
- `mcp` — `harness-mcp --http` on port 8010; compose refuses to start it
  without `HARNESS_MCP_TOKEN` set, because an unauthenticated MCP server on a
  non-loopback interface would expose the whole strategy workspace

```bash
HARNESS_MCP_TOKEN=<pick-a-secret> docker compose up --build
```

Known issue in v0.1.0: the image build fails on arm64 hosts (Apple Silicon
included). `nautilus_trader` 1.216+ requires `pyarrow>=19.0.1`, which
conflicts with this project's `pyarrow<19` pin, so pip backtracks to 1.215 —
which has no linux-arm64 wheel — and its sdist build then fails on a build
dependency (`cython==3.1.0a1`) that is no longer on PyPI. On linux/amd64 the
dependency set resolves cleanly (`nautilus_trader==1.209.0`,
`pyarrow==18.1.0`). Until the pins are reconciled: build on an x86_64 host, or
skip Docker and use the venv install above (macOS arm64 wheels exist, so the
local install works fine on Apple Silicon).

## Where to go next

- [configuration.md](configuration.md) — every environment variable, the data
  directory layout, SQLite vs Postgres.
- [building-agents.md](building-agents.md) — connecting your own agent (Claude
  Code, Codex, Cursor, custom loops) via CLI, MCP, or the Python library.
- [backtesting-and-gates.md](backtesting-and-gates.md) — the walk-forward and
  gate discipline that a single backtest is not a substitute for.
- [architecture.md](architecture.md) — how the compiler, engine, gates, and
  brain fit together.
- [../CONTRIBUTING.md](../CONTRIBUTING.md) — dev setup and what PRs are
  welcome.
