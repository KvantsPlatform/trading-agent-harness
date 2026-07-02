# MCP server

MCP (Model Context Protocol) is an open protocol that lets AI agents call typed tools on external servers — Claude Code, Codex, Cursor, and most agent runtimes speak it natively. `harness-mcp` exposes the full strategy loop (catalog → build → validate → backtest → gate → score → remember) as 28 tools and 5 prompts, so any MCP client can drive the harness without touching HTTP or the CLI.

The tools persist strategies to the same SQLite database and data directory as the CLI and HTTP API (`HARNESS_DATA_DIR`, default `~/.trading-agent-harness`), so you can mix surfaces freely. For the HTTP API see [docs/api.md](./api.md).

## Quickstart (stdio)

After `pip install -e ".[dev]"` (see the root [README](../README.md) for install), the `harness-mcp` console script serves stdio by default — your agent launches it as a subprocess; stdout carries the protocol, logs go to stderr:

```bash
harness-mcp
```

From a checkout without installing:

```bash
PYTHONPATH=. python -m harness_mcp
```

```text
$ python -m harness_mcp --help
usage: harness-mcp [-h] [--http] [--host HOST] [--port PORT]
                   [--log-level {debug,info,warning,error,critical}]

MCP server for the trading-agent harness (stdio by default; --http for
streamable HTTP).
```

Useful environment variables for the server process:

| Variable | Effect |
|---|---|
| `HARNESS_DATA_DIR` | Writable root for the SQLite DB, OHLCV parquet cache, and brain files (default `~/.trading-agent-harness`) |
| `KVANTS_FORCE_SYNTHETIC=1` | Deterministic synthetic OHLCV instead of live CCXT fetches — offline, reproducible backtests |
| `HARNESS_MCP_USER` | Label written onto rows this server creates (`MCPJob.user_id`); purely cosmetic, default `local` |
| `HARNESS_MCP_TOKEN` | Bearer token for `--http` mode (below); ignored on stdio |

## Client configuration

### Claude Code

Project-scoped `.mcp.json` at the repo root (or `claude mcp add`):

```json
{
  "mcpServers": {
    "trading-harness": {
      "command": "harness-mcp",
      "args": [],
      "env": {
        "KVANTS_FORCE_SYNTHETIC": "1"
      }
    }
  }
}
```

If the package is not on the client's PATH, point `command` at the venv script (e.g. `/path/to/repo/.venv/bin/harness-mcp`).

### Codex

`~/.codex/config.toml`:

```toml
[mcp_servers.trading-harness]
command = "harness-mcp"
args = []
env = { KVANTS_FORCE_SYNTHETIC = "1" }
```

### Cursor

`.cursor/mcp.json` in the project (or `~/.cursor/mcp.json` globally) — same shape as Claude Code:

```json
{
  "mcpServers": {
    "trading-harness": {
      "command": "harness-mcp",
      "env": { "KVANTS_FORCE_SYNTHETIC": "1" }
    }
  }
}
```

## HTTP mode

`--http` serves streamable HTTP at `/mcp` instead of stdio. Auth is a single static bearer token from `HARNESS_MCP_TOKEN`; without it the server refuses to bind anything but loopback:

```bash
PYTHONPATH=. python -m harness_mcp --http --host 0.0.0.0
```

```text
refusing to bind 0.0.0.0:8010 without HARNESS_MCP_TOKEN set — an unauthenticated MCP server must stay on 127.0.0.1. Set HARNESS_MCP_TOKEN or drop --host.
```

(exit code 2). With a token:

```bash
HARNESS_MCP_TOKEN=docs-demo-token PYTHONPATH=. python -m harness_mcp --http --port 8123
```

```text
harness-mcp listening on http://127.0.0.1:8123/mcp (auth: bearer token)
```

Requests without the token get a 401:

```text
$ curl -s -i http://127.0.0.1:8123/mcp -X POST -H 'Content-Type: application/json' -d '{}' | head -8
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer

{"error": "invalid_or_missing_bearer_token"}
```

With `Authorization: Bearer <token>` the endpoint speaks normal streamable-HTTP MCP (the `initialize` handshake returns the server's instructions and capabilities).

| Flag / env | Default | Meaning |
|---|---|---|
| `--http` | off | streamable HTTP instead of stdio |
| `--host` / `HARNESS_MCP_HOST` | `127.0.0.1` | bind host; non-loopback requires `HARNESS_MCP_TOKEN` |
| `--port` / `HARNESS_MCP_PORT` | `8010` | bind port |
| `--log-level` / `HARNESS_MCP_LOG_LEVEL` | `info` | log verbosity |
| `HARNESS_MCP_ALLOWED_HOSTS` / `HARNESS_MCP_ALLOWED_ORIGINS` | localhost only | CSV extensions to the DNS-rebinding allowlist (token-less loopback mode only; with a token, rebinding protection is off because the token gates access) |

The Docker Compose `mcp` service runs exactly this mode and refuses to start without `HARNESS_MCP_TOKEN` (see `docker-compose.yml`).

## Tools

28 tools. Structured failures come back as `{"ok": false, "error": ...}` payloads (compiler diagnostics, engine errors) so agents can read the failure and self-correct; plain bad arguments (unknown node type, missing id) raise regular tool errors. Long results (`run_backtest*`, `run_walk_forward`) also persist an `MCPJob` row and return its `job_id`.

### Orient: catalog and templates

| Tool | Arguments | What it does |
|---|---|---|
| `whoami` | — | Server identity: version, data dir, DB dialect, catalog path, tool/prompt counts, whether synthetic data is forced. Call once per session. |
| `get_node_catalog` | `category?`, `compact=true` | List the 71 node types (8 categories: data, indicator, condition, logic, signal, risk, sizing, execution). Compact rows carry type, label, tier, handle ids. |
| `describe_node` | `node_type` | Full spec for one node: every param (type, default, min/max, options) and the typed input/output handles `wire_nodes` needs. |
| `list_templates` | — | The 16 curated, validated template strategies (trend, mean-reversion, breakout, stock samples, ...). |
| `get_template` | `template_id` | Full template payload including `graph_json`. |

### Create and persist strategies

| Tool | Arguments | What it does |
|---|---|---|
| `create_strategy` | `name?`, `description=""`, `graph_json?`, `meta_json?`, `template_id?` | Create a saved strategy from an inline graph, a template, or nothing (empty graph). Graphs containing a `price-feed` node are validated on write. Returns the numeric `id` used by every other tool. |
| `list_strategies` | `limit=50` (1–200) | Summary rows, most recently updated first, with last-backtest metrics. |
| `get_strategy` | `strategy_id` | One strategy in full: graph, metadata, last-backtest summary. |

There is no delete tool (and no CLI verb for it); the HTTP API's `DELETE /api/strategies/{id}` is the only way to delete.

### Mutate the graph

| Tool | Arguments | What it does |
|---|---|---|
| `set_graph` | `strategy_id`, `graph_json`, `validate=false` | Replace the whole graph. `validate=true` rejects broken graphs at write time; the default lets you save work-in-progress. |
| `add_node` | `strategy_id`, `node_type`, `params?`, `node_id?`, `position?` | Add one node; omitted params get catalog defaults. |
| `wire_nodes` | `strategy_id`, `source`, `source_handle`, `target`, `target_handle`, `op="connect"`, `edge_id?` | Connect (or `op="disconnect"`) two handles. Connections are type-checked against catalog `dataType`s; each input handle accepts at most one edge. |
| `set_node_param` | `strategy_id`, `node_id`, `params_patch`, `replace=false` | Patch (or fully replace) one node's params. |

### Validate and backtest

| Tool | Arguments | What it does |
|---|---|---|
| `validate_strategy` | `strategy_id?` or `graph_json?` | Validate + compile. Returns `{ok, errors, warnings, compiled?}`. Fix every error before backtesting. Stock-shaped graphs also run the graph-derived stock gates. |
| `run_backtest` | `strategy_id?`/`graph_json?`, `start_date="2024-01-01"`, `end_date="2024-12-31"`, `initial_capital=10000`, `timeframe_override?`, `auto_refine=false`, `fee_rate_maker=0.0002`, `fee_rate_taker=0.00055`, `include_funding=true`, `slippage_bps?` | Single-asset backtest. Read `metrics`, `validation_gate`, and — when no trades fired — `zero_trade_diagnosis`. Stamps a last-backtest summary onto the strategy row. |
| `run_backtest_multi_asset` | `assets` (≤60), `strategy_id?`/`graph_json?`, `exchange?`, dates, `initial_capital`, `timeframe_override?`, `universe_snapshot?` | Same graph across many venue symbols (`"BTC/USDT:USDT"`); one full backtest per asset plus an aggregate row. `universe_snapshot` swaps in a frozen symbol list to avoid survivorship bias. |
| `run_backtest_sweep` | `timeframes` (1–8), `strategy_id?`/`graph_json?`, dates, `initial_capital` | Same graph at multiple timeframes; returns a result-per-timeframe table plus `best_timeframe`/`best_sharpe`. |
| `run_walk_forward` | `strategy_id?`/`graph_json?`, dates, `initial_capital`, `n_segments=5` (2–20) | Anchored walk-forward: per-segment in-sample vs out-of-sample metrics, walk-forward efficiency (`wfe`), and a `verdict`. A strategy that only performs in-sample is overfit. Note: with anchoring, the first segment is training-only, so the report contains `n_segments − 1` out-of-sample segments. |

### Gate and cost the result

| Tool | Arguments | What it does |
|---|---|---|
| `run_gates` | `gate="all"` (or `lookahead`, `sample_size`, `costs`, `oos_gap`, `leverage`, `significance`), `strategy_id?`/`graph_json?`, `walk_forward_report?`, `min_trades=20`, `cost_per_trade_bps=10.0`, `min_ratio=3.0`, `max_sharpe_gap=0.5`, `cap=100.0`, `min_t_stat=2.0` | Research-quality gates. `lookahead` needs only the graph; every other gate needs `walk_forward_report`; `leverage` and `all` need both. Treat a failing gate as a hard stop — fix the strategy, don't rationalize the failure. |
| `cost_model` | `venue`, `asset`, `notional_usd`, `side="long"`, `hours_held=1.0`, `funding_rate_per_window=0.0001` | All-in round-trip cost of one hypothetical trade: taker fees, slippage, funding, impact, total, and `per_unit_bps`. If your expected edge per trade is below `per_unit_bps`, the strategy loses money after costs. |

**Report-shape caveat (v0.1.0).** The report-based gates parse `walk_forward_report` as a `WalkForwardReport` dict — `{"windows": [{train_start, train_end, test_start, test_end, train_sharpe, test_sharpe, train_trades, test_trades, train_max_dd, test_max_dd, test_returns}, ...]}`. The `run_walk_forward` tool returns a different, `segments`-shaped payload; pass it straight in and the gates see zero windows and fail closed (`"0 OOS trades across 0 windows"`), which is a false negative — the direction this project prefers, but not a real evaluation. To get a real gate run, supply a `windows`-shaped report: the CLI's `harness walk-forward` verb emits exactly that shape, or build one yourself from per-window backtests. The lookahead gate is unaffected (graph-only, static lint — passing it does not prove absence of look-ahead).

### Import and export

| Tool | Arguments | What it does |
|---|---|---|
| `export_strategy_json` | `strategy_id` | Portable `.kvants.json` payload; round-trips via `create_strategy(graph_json=payload["graph_json"])`. |
| `export_pine` | `strategy_id?`/`graph_json?`, `strategy_name?` | Transpile to TradingView Pine Script v6. Check `unsupported_nodes` — those parts of the graph are NOT represented in the Pine output. |
| `import_pine` | `pine_script`, `name="Imported Pine Strategy"`, `description=""`, `asset="BTC/USDT:USDT"`, `timeframe?`, `exchange="okx"`, `save=true` | Pine v6 → graph. Unmappable constructs become `pine-custom` nodes run by the built-in Pine interpreter; check `summary.reasons` / `summary.rejected`. Parse failures return `{ok: false, error}` with line/column. |

### Remember (the strategy brain)

| Tool | Arguments | What it does |
|---|---|---|
| `get_brain` | `strategy_id`, `sections?`, `events_limit=20` | The strategy's persistent markdown memory, event log, and (when present on disk) structured analytic sections. Read it before modifying a strategy you didn't just create. Sections that were never computed come back `{available: false}`. |
| `append_brain_note` | `strategy_id`, `heading`, `body` | Append a timestamped note: what you changed, what backtest/gates said, what to try next. This is how learnings survive across sessions. |

### Creation gym

| Tool | Arguments | What it does |
|---|---|---|
| `creation_affordances` | — | The node grammar recipes compile into: per-category node counts, full node specs with `recipe_safe` flags, `recipe_safe_nodes`, `compatible_edges`. Note it does NOT list the recipe families — those live in `creation_compile_recipe`'s docs below. |
| `creation_compile_recipe` | `recipe` | Compile a compact recipe into a full graph. Families in v0.1.0: `mean_reversion`, `trend_following`, `volatility_breakout`, with knobs like `asset`, `timeframe`, `side`, `rsi_period`, `entry_level`, `fast_period`/`slow_period`, `size_pct`, `leverage`, `stop_loss_pct`, `take_profit_pct`. Returns the bare graph (`{schema_version, nodes, edges}`). |
| `creation_score` | `metrics` | Composite quality score (0–100 + grade) with per-component breakdown and penalties. Feed it walk-forward-derived fields (`oos_sharpe`, `walk_forward_efficiency`, `trade_count`, ...) — raw single-backtest metrics score near zero by design. |
| `creation_benchmark` | — | Runs the planted-edge benchmark suite (`planted_edges_v1`, 5 cases — slow: many backtests). Sanity baseline that recipe → graph → backtest → score works on this installation. |

## Prompts

Five prompts package common workflows as pre-written instructions for the client's model:

| Prompt | Arguments | Purpose |
|---|---|---|
| `harness:design-strategy` | `description` (required), `asset="BTC/USDT:USDT"`, `timeframe="4h"` | Build a strategy from a natural-language request, then validate, backtest, walk-forward, gate, and record a brain note. |
| `harness:diagnose-backtest` | `strategy_id` | Fetch, read the brain, re-validate, re-backtest, study `zero_trade_diagnosis`, apply one concrete fix, confirm, log. |
| `harness:explain-strategy` | `strategy_id` | Summarize signal path, risk controls, sizing, last backtest quality, and missing safeguards. |
| `harness:port-pine-script` | `pine_script` (required), `name` | Import a Pine script, review what didn't map, validate, backtest, round-trip export. |
| `harness:creation-loop` | `goal` (required), `iterations=5` | Budgeted recipe → compile → validate → backtest → score loop, keeping the best candidate, then walk-forward + gates + brain note on the winner. |

## A worked session

Real transcript (server run with `KVANTS_FORCE_SYNTHETIC=1` and a throwaway `HARNESS_DATA_DIR`; outputs trimmed). Note the honest ending: the strategy fails gates, and that is the correct outcome to record.

`whoami` — confirm the surface and storage:

```json
{
  "server": "trading-agent-harness",
  "version": "0.1.0",
  "user_id": "local",
  "surface": {"tools": 28, "prompts": 5, "resources": 0},
  "data_dir": "/tmp/harness-docs.x7eu",
  "database": "sqlite",
  "catalog_path": ".../harness_core/catalog/data/node-catalog.json",
  "synthetic_data_forced": true
}
```

`get_node_catalog(category="signal")` — learn the building blocks:

```json
{"count": 8, "nodes": ["cross-sectional-momentum", "delta-neutral-carry", "pairs-trade",
 "entry-long", "entry-short", "exit-long", "exit-short", "flip-position"]}
```

`create_strategy(name="Docs momentum demo")` → `{"id": 1, ...}` (empty graph), then `get_template("momentum-crossover")` and `set_graph(strategy_id=1, graph_json=<template graph>, validate=true)` → 15 nodes, 19 edges saved.

`validate_strategy(strategy_id=1)`:

```json
{"ok": true, "errors": [], "warnings": []}
```

`run_backtest(strategy_id=1, start_date="2024-01-01", end_date="2024-06-30")`:

```json
{
  "status": "ok",
  "job_id": "job_33a9492e59c4485d",
  "metrics": {"sharpe_ratio": -0.084, "win_rate": 27.27, "max_drawdown_pct": 10.697, "total_return_pct": -1.049},
  "validation_gate": {
    "sample_size": {"pass": true, "value": 22, "threshold": 15, "message": "22 trades vs min 15"},
    "sharpe_ci": {"pass": false, "value": -2.867, "threshold": 0.25, "message": "95% CI lower bound: -2.867"}
  }
}
```

`run_walk_forward(strategy_id=1, ..., n_segments=3)`:

```json
{"verdict": "FAIL", "wfe": 0.0, "message": "WFE=0.00 < 0.3 — overfit", "n_segments": 2}
```

`run_gates(gate="lookahead", strategy_id=1)` — graph-only gate, works directly:

```json
{"name": "lookahead", "passed": true,
 "detail": "No known static leak patterns (static lint only — does NOT prove absence of look-ahead; verify with an out-of-sample/forward re-simulation)"}
```

`run_gates(gate="all", strategy_id=1, walk_forward_report=<wf payload>)` → `{"passed": false, "failed_count": 3}` with per-gate results and remediation strings plus a markdown report (see the report-shape caveat above — with the `segments` payload the report-based gates fail closed on zero windows).

`append_brain_note(strategy_id=1, heading="Session 1: baseline momentum-crossover", body="Synthetic-data run 2024-01..2024-06. Sharpe -0.084, walk-forward verdict FAIL (WFE 0.0). Failing gates are a hard stop.")` — the note lands under the brain's decision log with a UTC timestamp, and the next session's `get_brain` starts from it.

The loop from here is: change one thing (`set_node_param` / `wire_nodes`), re-validate, re-backtest, re-gate, re-record. A negative-Sharpe, gate-failing strategy that is honestly documented is a better outcome than a curve-fit one that "passes". Passing every gate still is not a claim of profit — and this release contains no live trading at all: nothing you build here places orders anywhere.
