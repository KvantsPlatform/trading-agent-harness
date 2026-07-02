# CLI reference (`harness`)

`harness` is the agent-facing command-line surface of the trading agent
harness. Every verb prints a single JSON document to stdout and communicates
success or failure through its exit code, so an agent (or a shell script) can
drive the full create → validate → backtest → gate → iterate loop without
parsing prose.

By default everything runs **in-process** — no server, no network. Passing
`--backend-url` (or setting `HARNESS_BACKEND_URL`) routes the core verbs
(validate / backtest / gates / cost-model / catalog / templates / creation)
through a running `harness-api` instead; all other verbs always run
in-process.

Install instructions live in the repository [README.md](../README.md). After
`pip install -e ".[dev]"` the `harness` console script is on your PATH. From a
bare checkout without installing:

```bash
PYTHONPATH=. python -m harness_cli.main --help
```

The two invocations are identical; the rest of this page writes `harness …`.

## Output and exit-code contract

- **stdout** carries exactly one JSON object (or array) per invocation,
  pretty-printed with 2-space indent. Nothing else is written to stdout.
- **stderr** carries human-readable `error: …` lines for usage problems and
  missing inputs.
- Piping into `head` (or any consumer that closes the pipe early) is treated
  as success, not an error.

| Exit code | Meaning |
|---|---|
| `0` | success / graph valid / gate passed |
| `1` | validation error / not found / gate failed / backtest errored |
| `2` | bad arguments or missing input data (e.g. gate run before walk-forward, mining verb without `--data-file`, the stubbed `hypothesis`/`stock-tools` verbs) |
| `3` | backend unreachable (only in `--backend-url` mode) |

Two verbs fold a quality judgment into the exit code: `backtest run` /
`quick-backtest` exit `1` when the run's `status` is not `"ok"`, and
`walkforward run` exits `1` when `mean_oos_sharpe <= 0`. Gates exit `1` on
`"passed": false` — which is the common case. Gates are designed to reject;
treat exit `1` from a gate as the system working, not breaking.

## Workspace conventions

Verbs that operate on "the current graph" resolve a **workspace directory**:
`HARNESS_WORKSPACE` (legacy `KVANTS_WORKSPACE`) if it points to an existing
directory, otherwise the current working directory. Every graph verb also
accepts an explicit `--graph PATH` (many also accept a positional path), so a
workspace is a convenience, not a requirement.

Files the CLI reads and writes inside the workspace:

| File | Written by | Read by |
|---|---|---|
| `current_graph.json` | you / your agent (e.g. `templates get --out`, `node-set`) | every graph verb that isn't given `--graph` |
| `latest_backtest.json` | `backtest run`, `quick-backtest` | `significance-test`, `factor-decompose` |
| `LATEST_WALK_FORWARD.json` | `walkforward run` | all `gate` verbs except `lookahead` |
| `GATE_REPORT.md` | `gate all` | you (human-readable gate report) |
| `BRAIN.md` | `brain append` / `brain milestone` (local-fallback mode) | `brain show`, `brain read` |
| `.workspace_init.json` | `diff` (snapshot on first call) | `diff` (baseline for later calls) |
| `node_catalog.json` | optional; only if you want to pin/override the packaged catalog | `catalog list`, `catalog show` |

A typical per-strategy workspace is just a directory you `cd` into (or point
`HARNESS_WORKSPACE` at); the CLI creates the artifacts as you work.

## Environment variables

| Variable | Effect |
|---|---|
| `HARNESS_WORKSPACE` (legacy `KVANTS_WORKSPACE`) | workspace directory; defaults to the cwd |
| `HARNESS_BACKEND_URL` (legacy `KVANTS_BACKEND_URL`) | route core verbs through a running `harness-api` |
| `HARNESS_API_TOKEN` (legacy `KVANTS_API_TOKEN`, `KVANTS_AUTH_TOKEN`) | bearer token sent with `--backend-url` requests |
| `HARNESS_STRATEGY_ID` (legacy `KVANTS_STRATEGY_ID`) | default `--strategy-id` for brain / learning verbs |
| `HARNESS_DATA_DIR` | writable data root (OHLCV cache, SQLite DB, brain storage); default `~/.trading-agent-harness` |
| `HARNESS_DATABASE_URL` | SQLAlchemy URL; default `sqlite:///<HARNESS_DATA_DIR>/harness.db` |
| `HARNESS_CATALOG_DIR` | override the packaged node-catalog directory |
| `KVANTS_FORCE_SYNTHETIC` | `1` forces synthetic GBM price data for all backtests (no network) |

A `.env` file in the cwd is loaded automatically when `python-dotenv` is
installed; plain environment variables always work.

On data honesty: backtests try real OHLCV via CCXT first and **fall back to
synthetic data** when the exchange is unreachable. Always check
`metrics.data_source` in backtest output — `ccxt` or `ccxt_fallback_<venue>_…`
means real prices; `synthetic_forced` / `synthetic_fallback_…` means generated
prices, and any Sharpe you see there says nothing about the real market.

## Global options

```text
usage: harness [-h] [--backend-url BACKEND_URL] <verb> ...
```

`--backend-url` — optional `harness-api` base URL (default: in-process).

## Catalog and templates

### `harness catalog list` (alias: `list-nodes`)

```bash
harness catalog list --category indicator   # --category optional
```

Prints `{"count": N, "nodes": [...]}` with one compact row per node type
(`type`, `category`, `label`, `tier`, input/output/param counts). The full
catalog has 71 nodes in 8 categories — see
[node-catalog.md](node-catalog.md).

### `harness catalog show <node_type>` (alias: `describe-node`)

```bash
harness describe-node rsi
```

```json
{
  "type": "rsi",
  "category": "indicator",
  "label": "RSI",
  "inputs": [{"id": "source", "label": "Source", "dataType": "ohlcv"}],
  "outputs": [{"id": "rsi", "label": "RSI", "dataType": "scalar"}],
  "params": {
    "period": {"type": "number", "default": 14, "min": 2, "max": 100},
    "source_field": {"type": "select", "default": "close", "options": ["close", "open", "high", "low"]}
  }
}
```

(Trimmed.) Unknown node type → `error: node type 'X' not in catalog` on
stderr, exit `1`. Always describe a node before wiring it — do not guess
handle ids or param names.

### `harness templates list` / `harness templates get <id> [--out PATH]`

16 built-in strategy templates (`momentum-crossover`, `mean-reversion`,
`rsi-bounce`, …). `templates get` prints the full template and, with `--out`,
writes just its `graph_json` — the quickest way to seed a workspace:

```bash
harness templates get momentum-crossover --out current_graph.json
```

## Graph inspection and editing

All of these default to `<workspace>/current_graph.json` and accept
`--graph PATH`.

### `harness validate` (alias: `graph validate [PATH]`)

Compile-checks the graph (validator + compiler, in-process).

```json
{
  "valid": true,
  "n_nodes": 15,
  "n_edges": 19,
  "warnings": []
}
```

On failure exit `1` with structured errors:

```json
{
  "valid": false,
  "errors": [
    {"code": "SCHEMA_OUTDATED", "message": "Graph is missing schema_version", "node_ids": [], "edge_ids": []}
  ],
  "warnings": []
}
```

### `harness summary`

Token-efficient snapshot: node/edge counts, `by_type` histogram, the price
feed, sizing, stop-loss and take-profit params, and all node ids. Use it as
the agent's first read instead of dumping the whole graph JSON.

### `harness diff`

First call snapshots the graph into `.workspace_init.json` and reports
`{"first_call": true, …}`. Subsequent calls report added/removed node ids and
per-node param changes:

```json
{
  "added": [],
  "removed": [],
  "param_changes": [
    {
      "node_id": "n_ema_fast",
      "type": "ema",
      "before": {"period": 12, "source_field": "close"},
      "after": {"period": 10, "source_field": "close"}
    }
  ],
  "edges_before": 19,
  "edges_after": 19
}
```

### `harness node-set <node_id> --param key=value [--param …]`

Updates params on one node and writes the graph back. Values are JSON-parsed
when possible (`period=14` becomes an int). Lower error surface than free-form
JSON editing:

```bash
harness node-set n_ema_fast --param period=10
```

```json
{
  "node_id": "n_ema_fast",
  "changed_params": {"period": 10},
  "all_params": {"period": 10, "source_field": "close"}
}
```

Unknown node id → exit `1`; malformed `--param` → exit `2`.

## Backtesting

### `harness backtest run [PATH] --start ISO --end ISO [--timeframe TF] [--capital N] [--out PATH]`

Full backtest over an explicit window. Persists the complete payload (equity
curve, trades, diagnostics) to `<workspace>/latest_backtest.json` and prints a
summary:

```bash
harness backtest run --start 2025-01-01 --end 2025-06-30
```

```json
{
  "status": "ok",
  "start": "2025-01-01",
  "end": "2025-06-30",
  "metrics": {
    "total_return_pct": -10.035,
    "sharpe_ratio": -1.376,
    "max_drawdown_pct": 14.226,
    "win_rate": 26.32,
    "trade_count": 19,
    "data_source": "synthetic_forced",
    "fill_model": "next_bar_open+1",
    "entry_diagnostic": {"…": "…"},
    "exit_diagnostic": {"stop_loss": 13, "take_profit": 4, "signal": 2, "…": "…"}
  },
  "n_trades": 19,
  "zero_trade_diagnosis": {"category": "trades_present", "headline": "19 trades executed"},
  "saved": "/path/to/workspace/latest_backtest.json"
}
```

(Heavily trimmed — the real `metrics` block includes slippage, funding,
leverage, liquidation, benchmark/alpha and per-node signal diagnostics.)
Exit `1` when `status != "ok"`.

### `harness quick-backtest [--days N]`

Last-`N`-days sanity check (default 30). Use it to verify a change is not
catastrophic before spending time on a full window:

```json
{
  "status": "ok",
  "days": "30",
  "trades": 2,
  "return_pct": 0.434,
  "sharpe": 0.271,
  "max_dd_pct": 5.148,
  "win_rate": 50.0,
  "data_source": "synthetic_forced"
}
```

Two trades in 30 days is not evidence of anything — that is what the
sample-size gate is for.

## Walk-forward, significance, costs, gates

### `harness walkforward run [PATH]` (alias: `walk-forward`)

Rolling train/test walk-forward: one in-process backtest per window,
aggregated into the report the gates consume. Saves
`<workspace>/LATEST_WALK_FORWARD.json`.

Flags: `--window` (train days, default 90), `--step` (default 30),
`--test-window` (default 30), `--start` (default 1y ago), `--end` (default
today), `--capital`, `--out`.

```bash
harness walkforward run --start 2025-01-01 --end 2025-06-30 --window 60 --step 30 --test-window 30
```

Output ends with the aggregate block (per-window detail and raw
`test_returns` above it):

```json
{
  "mean_oos_sharpe": 0.271,
  "oos_sharpe_std": 0.0,
  "is_oos_gap_sharpe": 4.411,
  "total_oos_trades": 8,
  "stability_score": 1.0
}
```

Exit `1` when `mean_oos_sharpe <= 0`.

### `harness significance-test [--n-permutations N] [--returns FILE]`

Sharpe CI, autocorrelation-corrected t-stat, and a sign-permutation test.
Reads `--returns FILE` (a JSON list, or an object with
`returns`/`daily_returns`/`equity_curve`), else the workspace
`latest_backtest.json`, else the walk-forward OOS returns. Exit `2` if no
returns are found.

```json
{
  "n_returns": 1079,
  "sharpe": -0.0259,
  "sharpe_ci_lower": -0.0908,
  "sharpe_ci_upper": 0.0356,
  "t_stat": -0.8506,
  "p_value": 0.3952,
  "autocorr_corrected": true,
  "effective_n": 1078.36,
  "permutation": {"real_sharpe": -0.0259, "percentile": 0.194, "n_permutations": 500}
}
```

### `harness cost-model --venue V --asset A --notional N [--side long|short] [--hours-held H] [--funding-rate R]`

Round-trip cost estimate in bps for `binance | bybit | okx | hyperliquid`:

```bash
harness cost-model --venue hyperliquid --asset BTC-USDT-PERP --notional 10000 --hours-held 8
```

```json
{
  "venue": "hyperliquid",
  "asset": "BTC-USDT-PERP",
  "taker_fee": 7.0,
  "slippage": 0.2,
  "funding": 8.0,
  "impact": 0.0,
  "total": 15.2,
  "per_unit_bps": 15.2
}
```

(Trimmed; a `detail` block breaks down entry/exit slippage and impact.)

### `harness gate <name>` / `harness gate all`

Pre-promotion gates. `lookahead` is graph-only; every other gate consumes the
walk-forward report (`--wfr PATH`, default
`<workspace>/LATEST_WALK_FORWARD.json`) and exits `2` if none exists — run
`walkforward run` first.

| Gate | Checks | Threshold flag (default) |
|---|---|---|
| `sample-size` | minimum OOS trade count | `--min-trades` (20) |
| `costs` | edge-vs-cost ratio | `--min-ratio` (3.0), `--cost-bps` (10.0) |
| `oos-gap` | IS-vs-OOS Sharpe gap | `--max-gap` (0.5) |
| `lookahead` | static look-ahead lint on the graph | — |
| `leverage` | leverage × max drawdown cap | `--cap` (100.0) |
| `significance` | autocorr-corrected t-stat | `--min-t` (2.0) |
| `all` | all of the above, writes `GATE_REPORT.md` | all flags above |

Each gate prints `{"name", "passed", "detail", "metric", "remediation"}`;
`gate all` wraps them with `passed`, `failed_count` and a markdown report.
A real run against the walk-forward above:

```json
{
  "passed": false,
  "failed_count": 4,
  "results": [
    {"name": "sample-size", "passed": false, "detail": "8 OOS trades across 4 windows (target ≥20)"},
    {"name": "costs", "passed": true, "detail": "Edge/cost ratio 3.57× (avg trade 35.7 bps vs cost 10.0 bps; target ≥3.0×)"},
    {"name": "oos-gap", "passed": false, "detail": "IS-OOS Sharpe gap 4.41 (target ≤0.50); mean OOS Sharpe 0.27"},
    {"name": "lookahead", "passed": true, "detail": "No known static leak patterns (static lint only — does NOT prove absence of look-ahead; verify with an out-of-sample/forward re-simulation)"},
    {"name": "leverage", "passed": false, "detail": "leverage 3.0× × max_dd 514.8% = 1544.4 (cap 100)"},
    {"name": "significance", "passed": false, "detail": "t-stat 0.28 (autocorr-corrected, p=0.7823); target t≥2.0 (one-sided, positive edge)"}
  ]
}
```

(Trimmed.) This is the expected shape of a first run: most candidates fail
most gates. The gates prefer false negatives over false positives — passing
all six still does not mean the strategy makes money, only that it survived
these specific checks.

## Mining and market context

The `mine` verbs compute statistics on **caller-supplied arrays** — the
harness does not fetch data for you here. Every subcommand exits `2` without
its data file. `--asset`, `--condition`, `--event`, `--leader`, `--follower`
are labels only.

| Subcommand | Data file shape | Other flags |
|---|---|---|
| `mine autocorrelation` | `--returns-file` JSON list (or `{"returns": [..]}`) | `--lags 1,4,24` |
| `mine conditional-moment` | `--data-file` `{"condition": [bool..], "target": [float..]}` | |
| `mine regime-conditional` | `--data-file` `{"regimes": [str..], "target": [float..]}` | `--regime` (required), `--metric` (default `mean`) |
| `mine event-response` | `--data-file` `{"target": [float..], "event_indices": [int..]}` | `--window-before` (4), `--window-after` (12) |
| `mine cross-asset-lag` | `--data-file` `{"leader": [float..], "follower": [float..]}` | `--lags 1,5,15,60` |

```bash
harness mine autocorrelation --returns-file returns.json --lags 1,4,24
```

```json
{
  "1": {"acf": 0.0339, "p_value": 0.4488, "n_obs": 500},
  "4": {"acf": 0.0588, "p_value": 0.1883, "n_obs": 500},
  "24": {"acf": -0.0122, "p_value": 0.7855, "n_obs": 500}
}
```

### `harness market-state --venue V --asset A`

**Stubbed in this release.** The live market-state fetchers are V1 stubs, so
this returns a 503 error payload and exits `1` until a data provider is
wired:

```json
{
  "error": "market state stubs not wired for binance: V1 stub; production wiring deferred",
  "status_code": 503
}
```

### `harness events --start ISO --end ISO [--types FOMC,CPI]`

Filters a small **bundled, static** event calendar (33 entries covering
2024–early-2025 FOMC/CPI dates and a few token unlocks). Windows outside that
coverage return `{"events": [], "count": 0}` — an empty result means "no
bundled data", not "no events".

```bash
harness events --start 2024-01-01 --end 2024-03-31 --types FOMC,CPI
```

```json
{
  "events": [
    {"date": "2024-01-31T19:00:00Z", "type": "FOMC", "impact": "high"},
    {"date": "2024-01-11T13:30:00Z", "type": "CPI", "impact": "high"}
  ],
  "count": 5
}
```

(Trimmed.)

### `harness factor-decompose [--returns FILE] [--factors FILE]`

Regresses the latest backtest returns (or `--returns FILE`) against
caller-supplied factor returns (`--factors` = `{"factor_name": [..]}`).
Without `--factors` it uses a zero `btc_return` baseline, which tells you
nothing — supply real factor series.

### `harness universe-pit --universe-def DEF --as-of ISO`

Point-in-time universe membership. Known defs: `top_10_by_mcap`,
`top_25_perps` (an unknown def returns a 400 error naming them).

```bash
harness universe-pit --universe-def top_10_by_mcap --as-of 2024-06-01
```

```json
{"universe_def": "top_10_by_mcap", "as_of": "2024-06-01", "assets": ["BTC", "ETH", "USDT", "BNB", "SOL", "XRP", "USDC", "ADA", "AVAX", "DOGE"]}
```

## Learning loop (harness DB)

`learning-report`, `learning-snapshot` and `learning-reoptimize` operate on
strategies stored in the harness database (`HARNESS_DATABASE_URL`). They need
a strategy id — `--strategy-id` or the `HARNESS_STRATEGY_ID` env var — and
exit `2` without one, or `1` with a 404 payload when the id does not exist:

```json
{"error": "strategy 1 not found", "status_code": 404}
```

These verbs compare live/paper fills against backtest expectations. In this
release nothing writes live fills (live trading does not exist here), so they
are only useful if you populate the DB yourself via the `harness_core` models
or the HTTP API. `learning-reoptimize` flags: `--reason` (`decay-fail |
drift-fail | cost-fail | agent-decision`), `--sweep-budget` (16),
`--wf-folds` (3), `--trials-per-fold` (8). The product's scheduled learning
loop is not part of the standalone harness — you trigger these by hand.

## Brain (strategy memory)

The brain is a per-strategy markdown decision log plus an analytic JSON layer.
Without a strategy id, `show`/`read`/`append`/`milestone` work purely on the
workspace `BRAIN.md` ("local-fallback" mode — no DB needed); `append` and
`milestone` create the file on first write. With `--strategy-id` (or
`HARNESS_STRATEGY_ID`) they use the DB copy instead.

| Verb | What it does |
|---|---|
| `brain show` | preview (first 1500 chars) of `BRAIN.md` or the DB brain |
| `brain read` | full brain markdown |
| `brain append --heading H --body B` | append a timestamped section to the decision log |
| `brain milestone --type T --note N` | structured append; `T` ∈ `hypothesis-locked, probe-passed, probe-failed, gate-pass, gate-fail, regime-observation, decision, override` |
| `brain facts [--limit N]` | structured brain events (DB, requires strategy id) |
| `brain graph` | analytic brain JSON (requires strategy id) |
| `brain layers` | layer summaries (requires strategy id) |

```bash
harness brain milestone --type gate-fail --note "gate all failed 4/6: sample-size, oos-gap, leverage, significance"
```

```json
{"ok": true, "heading": "gate-fail", "mode": "local-fallback"}
```

Two honesty notes baked into the output: forecast-flavoured brain content is
labelled "hypotheses until backed by backtest or live evidence", and `brain
layers` ships only the analytic ("second") layer — the product's
actual/forecast/live layers are not vendored.

## Creation gym

### `harness creation affordances`

Prints the full node grammar (`creation-affordances-v1`): all 71 nodes with
inputs, outputs and param specs, plus category counts. This is the
machine-readable version of [node-catalog.md](node-catalog.md).

### `harness creation compile-recipe <recipe.json>` (alias: `recipe compile`)

Compiles a high-level recipe (family + params) into a full validated graph.
Flags: `--strategy-id` (default `creation_recipe`), `--out PATH`. Example
recipes ship in [examples/recipes/](../examples/recipes/):

```bash
harness recipe compile examples/recipes/mean_reversion.json --out graph.json
```

```json
{"valid": true, "strategy_id": "creation_recipe", "node_count": 9, "edge_count": 10, "graph": {"…": "…"}}
```

Exit `1` with `{"valid": false, "error": …}` when the recipe or resulting
graph is invalid.

### `harness creation score <metrics.json>`

Scores a candidate 0–100 on robustness, not raw Sharpe. Expected input keys:
`oos_sharpe`, `walk_forward_efficiency`, `parameter_stability`,
`factor_residual_alpha`, `cost_survival`, `trade_count`, `node_count`,
`p_hacking_flags` (missing keys default to 0 and score badly — that is
deliberate).

```json
{
  "candidate_id": "c1",
  "score": 68.43,
  "grade": "B",
  "components": {"oos_sharpe": 19.2, "walk_forward_efficiency": 12.0, "parameter_stability": 10.5, "…": "…"},
  "penalties": {}
}
```

### `harness creation benchmark`

Deterministic planted-edge benchmark for evaluating creation loops.

## Pine Script import / export

### `harness import-pine <file.pine> [--asset A] [--timeframe TF] [--exchange E] [--out PATH]`

Parses a Pine v6 strategy into a node graph (defaults: asset
`BTC/USDT:USDT`, exchange `okx`). Prints node/edge counts, a summary with
`tunable_params` and any rejected constructs, and the graph. A minimal RSI
strategy imports cleanly:

```json
{
  "valid": true,
  "n_nodes": 12,
  "n_edges": 12,
  "summary": {
    "n_standard": 7,
    "n_custom": 0,
    "tunable_params": [{"name": "rsiLen", "value": 14, "type": "int", "label": "RSI Length", "param": "period"}],
    "rejected": [],
    "strategy_props": {"title": "RSI Bounce", "overlay": false}
  }
}
```

(Trimmed.) Not every Pine construct maps; failures return
`{"valid": false, "error": …}` with a validator error code and exit `1`.

### `harness export-pine [PATH] [--name TITLE] [--out FILE]`

Compiles the graph and transpiles it to a Pine Script v6 strategy. The
generated script header documents parity caveats (data source, slippage, fill
model differences between Pine's idealised simulation and this backtester) —
read them before trusting TradingView numbers.

```bash
harness export-pine --out strategy.pine
```

```json
{"ok": true, "out": "strategy.pine", "warnings": [], "unsupported_nodes": []}
```

## Stubbed verbs

Two verb groups keep their CLI surface but are intentionally not functional in
the standalone harness. Both print an explanatory error and exit `2`:

- `harness hypothesis best-of-n --prompt "…"` — requires an LLM provider
  bridge that is not included. Your agent *is* the LLM here; generate
  hypotheses yourself and log them with `brain milestone --type
  hypothesis-locked`.
- `harness stock-tools symbol-search|data-coverage|universe-summary` —
  requires an Alpaca-wired build. Stock *templates* and stock nodes exist in
  the catalog, but the stock data fetch is stubbed in this release.

## Worked example: template → iterate → gate

Everything below was run verbatim with `KVANTS_FORCE_SYNTHETIC=1` (synthetic
data, deterministic, no network) and `HARNESS_WORKSPACE` pointing at an empty
directory. Outputs shown trimmed.

```bash
export HARNESS_WORKSPACE=/tmp/harness-ws   # or just cd into your workspace dir
export KVANTS_FORCE_SYNTHETIC=1            # drop this to use real CCXT data

# 1. Seed the workspace from a template and sanity-check it
harness templates get momentum-crossover --out /tmp/harness-ws/current_graph.json
harness validate
# {"valid": true, "n_nodes": 15, "n_edges": 19, "warnings": []}
harness summary

# 2. Tweak a parameter and confirm what changed
harness diff                                  # first call snapshots the baseline
harness node-set n_ema_fast --param period=10
harness diff                                  # shows the before/after param change

# 3. Quick sanity, then a real window
harness quick-backtest --days 30
# {"status": "ok", "trades": 2, "sharpe": 0.271, "data_source": "synthetic_forced", …}
harness backtest run --start 2025-01-01 --end 2025-06-30
# {"status": "ok", "metrics": {"trade_count": 19, "sharpe_ratio": -1.376, …},
#  "saved": "/tmp/harness-ws/latest_backtest.json"}

# 4. Walk-forward, then gates
harness walkforward run --start 2025-01-01 --end 2025-06-30 --window 60 --step 30 --test-window 30
# {…, "mean_oos_sharpe": 0.271, "total_oos_trades": 8, …}
harness gate all
# exit 1 — {"passed": false, "failed_count": 4, …} and GATE_REPORT.md written

# 5. Statistical check and a memory entry
harness significance-test --n-permutations 500
# {"t_stat": -0.85, "p_value": 0.395, …} — indistinguishable from noise
harness brain milestone --type gate-fail --note "gate all failed 4/6: sample-size, oos-gap, leverage, significance"
```

That failing gate run is the honest baseline: a template on synthetic data
*should* fail. The loop from here is: change one thing (`node-set`), re-run
steps 3–5, and only consider a candidate interesting when `gate all` passes
on **real** data — and even then, passing a gate is not profit. There is no
live trading in this release; the end state of this CLI is a validated,
gated, exported strategy, not an order on an exchange.
