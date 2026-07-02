# Trading agent harness

A self-contained, forkable harness where you connect **your own AI agent** —
Claude Code, Codex, Cursor, a custom Python loop — and let it create,
validate, backtest, gate, score, and iterate node-graph trading strategies.
The harness is the referee, not the trader: it constrains what an agent can
build and then measures whether the result survives realistic costs and
out-of-sample testing.

**This release (v0.1.0) does not trade live.** There is no path from a
strategy to a real exchange order. See [Safety and limitations](#safety-and-limitations).

## The thesis

Unconstrained LLM trading agents fail in predictable ways: they invent
indicators and node types that do not exist, they overfit after seeing
backtest results, they ignore fees, slippage, and funding, and they report
only survivors. The harness answers with four mechanisms:

1. **A constrained grammar.** Strategies are node graphs built from a fixed
   catalog of 71 node types in 8 categories. A strict validator rejects
   anything outside the grammar — hallucinated nodes, bad params,
   incompatible wiring — with machine-readable errors the agent can
   self-correct from.
2. **Measurement with realistic costs.** Backtests run on a
   NautilusTrader-backed engine with fees, slippage, and funding modeled,
   next-bar-open fills, and entry/exit diagnostics that explain why trades
   did or did not happen.
3. **Hard gates.** Six research gates (sample size, edge-vs-cost ratio,
   in-sample/out-of-sample gap, lookahead lint, leverage cap,
   autocorrelation-corrected significance) block weak candidates. Gates
   prefer false negatives over false positives: a real edge rejected is
   cheaper than a fake edge deployed.
4. **Scoring and memory.** A creation gym scores candidates, benchmarks
   agents on deterministic planted-edge cases, and a per-strategy "brain"
   preserves the reason for each decision across sessions.

Passing every gate does not mean a strategy is profitable. It means the
strategy has not yet failed the checks that catch the most common kinds of
research fraud.

## Features

- 71-node strategy catalog across 8 categories (data, indicator, condition,
  logic, signal, sizing, risk, execution) plus 16 built-in templates
- Graph validator + compiler with structured, agent-readable errors
- Backtest engine on [NautilusTrader](https://github.com/nautechsystems/nautilus_trader):
  cost model (fees, slippage, funding), next-bar-open fill model, per-node
  entry/exit diagnostics
- Multi-asset backtests, parameter sweeps (Optuna TPE), rolling walk-forward
- Six research gates plus standalone statistics: autocorrelation-corrected
  t-stats, bootstrap Sharpe confidence intervals, permutation tests
- Creation gym: affordance map, compact strategy recipes, candidate scoring,
  deterministic planted-edge benchmark suite
- Pine Script v6 export and Pine import (TradingView interop)
- Per-strategy brain (markdown + structured events) and a caller-driven
  live-vs-backtest learning loop
- Data without API keys: deterministic seeded synthetic OHLCV (fully
  offline) or real OHLCV from public CCXT endpoints
- One core, four surfaces: `harness` CLI, `harness-mcp` MCP server
  (28 tools, 5 prompts), `harness-api` HTTP service, and the
  `harness_core` Python library

## Quickstart (5 minutes)

Python 3.12 or newer is required (a `nautilus_trader` constraint).

```bash
git clone https://github.com/KvantsPlatform/trading-agent-harness.git
cd trading-agent-harness
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Everything below runs fully offline against deterministic synthetic data —
no exchange access, no API keys:

```bash
export KVANTS_FORCE_SYNTHETIC=1

harness catalog list        # 71 node types
harness graph validate examples/graphs/ema-cross.json
harness backtest run examples/graphs/ema-cross.json --start 2024-01-01 --end 2024-06-30
```

The backtest prints full metrics as JSON (trimmed):

```json
{
  "status": "ok",
  "metrics": {
    "total_return_pct": -1.049,
    "sharpe_ratio": -0.084,
    "max_drawdown_pct": 10.697,
    "win_rate": 27.27,
    "trade_count": 22,
    "total_slippage_cost_usd": 126.21,
    "data_source": "synthetic_forced",
    "fill_model": "next_bar_open+1"
  }
}
```

Yes, the bundled example loses money. Now harden it — workspace commands
operate on `current_graph.json` in the current directory:

```bash
mkdir demo && cd demo
cp ../examples/graphs/ema-cross.json current_graph.json
harness walkforward run     # rolling OOS windows -> LATEST_WALK_FORWARD.json
harness gate all            # exit code 1 on failure
```

```json
{
  "passed": false,
  "failed_count": 5,
  "results": [
    {"name": "sample-size",  "passed": false, "detail": "18 OOS trades across 9 windows (target ≥20)"},
    {"name": "costs",        "passed": false, "detail": "Edge/cost ratio 0.15× (avg trade 1.5 bps vs cost 10.0 bps; target ≥3.0×)"},
    {"name": "oos-gap",      "passed": false, "detail": "IS-OOS Sharpe gap 2.46 (target ≤0.50); mean OOS Sharpe -0.06"},
    {"name": "lookahead",    "passed": true,  "detail": "No known static leak patterns (static lint only ...)"},
    {"name": "leverage",     "passed": false},
    {"name": "significance", "passed": false, "detail": "t-stat 0.02 (autocorr-corrected, p=0.9847); target t≥2.0"}
  ]
}
```

The demo strategy failing 5 of 6 gates is the harness working as intended.
The interesting loop is what your agent does next: read the remediations,
mutate the graph (`harness node-set n_ema_fast --param period=10`),
re-validate, re-test — and reject the candidate if it still cannot clear the
gates.

Run the test suite to confirm the install:

```bash
pytest   # 232 passed
```

If you skip `pip install -e .`, every command also works from a checkout as
`PYTHONPATH=. python -m harness_cli.main <verb>`.

## Connect your agent

Three integration surfaces share the same core (`harness_core.api`) and the
same node catalog — pick whichever fits your agent. The CLI works on graph
files in a workspace directory; MCP and the HTTP API persist strategies to
SQLite (see [docs/faq.md](docs/faq.md) for the split).

### 1. CLI (`harness`)

For coding agents that execute shell commands, and for CI. Every verb prints
JSON to stdout; exit codes are stable (0 success, 1 validation/gate failure,
2 bad arguments).

```bash
export KVANTS_FORCE_SYNTHETIC=1
harness describe-node rsi                 # full spec for one node type
harness templates list                    # 16 starting points
harness creation compile-recipe examples/recipes/trend_following.json
harness creation benchmark                # planted-edge agent benchmark
harness cost-model --venue bybit --asset BTC-USDT-PERP --notional 5000
```

Verb groups: `catalog`, `templates`, `graph`, `summary`/`diff`/`node-set`,
`backtest`, `walkforward`, `significance-test`, `cost-model`, `gate`,
`mine`, `factor-decompose`, `universe-pit`, `events`, `learning-*`, `brain`,
`creation`, `import-pine`/`export-pine`. See `harness --help`.

### 2. MCP (`harness-mcp`) — 28 tools, 5 prompts

For Claude Code, Codex, Cursor, and any other MCP client. Stdio is the
default transport (the client launches the server as a subprocess — no port,
no token):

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

For Claude Code specifically: `claude mcp add trading-harness -- harness-mcp`,
or copy [examples/agents/claude-code/.mcp.json](examples/agents/claude-code/.mcp.json)
into your project. Tools cover the full loop: `get_node_catalog`,
`create_strategy`, `add_node`, `wire_nodes`, `set_node_param`,
`validate_strategy`, `run_backtest`, `run_walk_forward`, `run_gates`,
`export_pine`, `import_pine`, `get_brain`, `creation_benchmark`, and more.

Remote deployments use streamable HTTP behind a static bearer token:

```bash
HARNESS_MCP_TOKEN=<secret> harness-mcp --http --host 0.0.0.0 --port 8010
# endpoint: http://<host>:8010/mcp  with  Authorization: Bearer <secret>
```

Without `HARNESS_MCP_TOKEN` the HTTP transport refuses to bind anything but
loopback. See [examples/agents/generic-mcp.md](examples/agents/generic-mcp.md).

### 3. Python library (`harness_core`)

For custom agent loops, notebooks, and batch evaluation. `harness_core.api`
is the transport-neutral orchestration layer the CLI, MCP server, and HTTP
API all call:

```python
import json
from harness_core import api

graph = json.load(open("examples/graphs/ema-cross.json"))

report = api.validate_graph_request(graph)
print(report["ok"])                       # True

result = api.run_backtest(api.BacktestRequest(
    graph_json=graph, start_date="2024-01-01", end_date="2024-06-30",
))
m = result["metrics"]
print(m["sharpe_ratio"], m["trade_count"], m["data_source"])
# -0.084 22 synthetic_forced
```

[examples/creation_loop.py](examples/creation_loop.py) is a complete
budgeted create → validate → backtest → walk-forward → score loop in pure
Python (no LLM required) — run it with `KVANTS_FORCE_SYNTHETIC=1 python
examples/creation_loop.py`.

### Also: HTTP API (`harness-api`)

A thin FastAPI wrapper over the same core for teams that want a shared
service (`/api/validate`, `/api/backtest`, `/api/gates/all`,
`/api/strategies`, ...). Optional single bearer token via
`HARNESS_API_TOKEN`.

```bash
harness-api &
curl -s http://127.0.0.1:8000/health
# {"status":"ok","service":"trading-agent-harness","version":"0.1.0"}
```

## Docker

```bash
HARNESS_MCP_TOKEN=<secret> docker compose up
```

Brings up `harness-api` on :8000 and `harness-mcp` (streamable HTTP) on
:8010, with a shared `/data` volume for the OHLCV cache and SQLite database.

## Repository layout

```text
trading-agent-harness/
  harness_core/            # the library everything else wraps
    catalog/data/          #   node-catalog.json (71 nodes) + strategy JSON reference
    compiler/              #   graph validator + graph -> IR compiler
    engine/                #   backtest (NautilusTrader), costs/, gates/, stats/,
                           #   walkforward/, sweep, mining/, factors/, events/,
                           #   universes/, market_state/, creation/, learning/
    exporters/             #   Pine Script v6 export
    pine_importer/         #   Pine -> graph import (parser in pine_parser/)
    brain/                 #   per-strategy memory
    data_service/          #   CCXT OHLCV/funding fetchers + parquet cache
    api.py                 #   transport-neutral orchestration (CLI/MCP/API call this)
    models.py              #   SQLAlchemy persistence (SQLite by default)
    config.py              #   HARNESS_* environment resolution
  harness_cli/             # `harness` console script
  harness_mcp/             # `harness-mcp` MCP server (stdio / streamable HTTP)
  harness_api/             # `harness-api` FastAPI service
  examples/                # example graph, recipes, agent configs, creation_loop.py
  knowledge/               # curated research notes for agents (costs, gates, regimes, ...)
  tests/                   # pytest suite (232 tests)
  Dockerfile, docker-compose.yml
```

## Documentation

| Document | What it covers |
| --- | --- |
| [docs/getting-started.md](docs/getting-started.md) | Clean checkout to first backtest, real-data run, benchmark, Docker |
| [docs/architecture.md](docs/architecture.md) | The five layers, package map, IR, data flow, design rationale |
| [docs/cli.md](docs/cli.md) | `harness` verb reference, exit codes, workspace semantics |
| [docs/mcp.md](docs/mcp.md) | The 28 tools and 5 prompts, transports, client setup |
| [docs/api.md](docs/api.md) | `harness-api` HTTP routes and auth |
| [docs/configuration.md](docs/configuration.md) | Every environment variable |
| [docs/node-catalog.md](docs/node-catalog.md) | The 71-node grammar, category by category |
| [docs/backtesting-and-gates.md](docs/backtesting-and-gates.md) | Cost model, fill model, walk-forward, the six gates, significance |
| [docs/creation-gym.md](docs/creation-gym.md) | Affordances, recipes, scoring, planted-edge benchmark |
| [docs/learning-loop.md](docs/learning-loop.md) | Live-vs-backtest telemetry, decay/drift detection, enforcement |
| [docs/building-agents.md](docs/building-agents.md) | Pointing your own agent at the harness, loop design, operating rules |
| [docs/safety.md](docs/safety.md) | What this release cannot do, containment layers, their limits |
| [docs/faq.md](docs/faq.md) | Common questions: keys, determinism, gates, Postgres, upstream |
| [examples/agents/](examples/agents/) | Ready-made Claude Code and generic MCP client setups |
| [knowledge/](knowledge/) | Research notes agents can load: cost awareness, gate rationale, failure modes, regime taxonomy, Pine gotchas |

## Safety and limitations

The blunt version — [docs/safety.md](docs/safety.md) has the full treatment.

- **No live trading.** v0.1.0 contains no strategy-to-exchange execution
  path. Backtesting and research only. (The one order-placing function in
  the codebase, `emergency_close_all` in
  `harness_core/exchanges/ccxt_adapter.py`, is a position-flattening utility
  vendored with the exchange adapter; nothing in the CLI, MCP server, or API
  calls it.)
- **Gates reject.** Passing a gate is not a profit forecast; it is the
  absence of a detected failure. The gates are tuned to prefer false
  negatives over false positives.
- **Synthetic data validates pipelines, not edges.** The offline generator
  is seeded GBM with volatility clustering — deterministic and great for
  testing that your agent's loop works, useless for discovering real market
  edges. Real data comes from public CCXT endpoints (no keys), with an
  explicit `data_source` field in every result so you always know which one
  you got.
- **Known stubs in this release.** US-equity (Alpaca) data fetching is not
  included — the stock path only reads a pre-existing parquet cache and
  raises otherwise. The market-state live fetchers are V1 stubs
  (`harness market-state` returns a structured "stubs not wired" error). The
  product's periodic learning scheduler is not vendored; you drive the
  learning loop yourself. `harness hypothesis best-of-n` requires an LLM
  bridge and is a stub here. The `mine` commands compute statistics on
  arrays you supply; they do not fetch history for you.
- **Not investment advice.** This is a research and evaluation system.
  Nothing here guarantees, or is designed to suggest, profitability.

## License

Apache-2.0 — see [LICENSE](LICENSE).

The harness depends on [nautilus_trader](https://github.com/nautechsystems/nautilus_trader)
(LGPL-3.0-or-later) as an unmodified, dynamically linked package dependency —
no NautilusTrader source is vendored here. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for all notable dependency
licenses.
