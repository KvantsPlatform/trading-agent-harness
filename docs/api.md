# HTTP API

`harness-api` is a thin FastAPI service over `harness_core.api` — the same transport-neutral functions the MCP server and CLI call. It adds HTTP routing, strategy CRUD persistence, Pine import/export orchestration, and optional single-token bearer auth. Nothing in it places live orders; this release has no live trading surface at all.

## API vs MCP vs CLI

| Use | When |
|---|---|
| HTTP API (this doc) | Your agent is a custom loop (Python `requests`, LangChain tool, cron job) or another service; you want plain JSON over HTTP, OpenAPI introspection, or strategy CRUD including delete. |
| [MCP server](./mcp.md) | Your agent is an MCP client (Claude Code, Codex, Cursor). Tools carry agent-oriented docstrings, structured `{ok: false}` failures, job records, and brain tools (`get_brain` / `append_brain_note`) that the API does not expose. |
| `harness` CLI | You are a human at a shell, or an agent that shells out; the CLI adds workflow verbs (workspace artifacts, `walk-forward` with gate-ready reports, significance tests, mining) beyond both HTTP surfaces. |

All three share one SQLite database and data directory (`HARNESS_DATA_DIR`, default `~/.trading-agent-harness`), so a strategy created over HTTP is visible to MCP and CLI and vice versa.

## Running

```bash
harness-api
```

| Env var | Default | Meaning |
|---|---|---|
| `HARNESS_API_HOST` | `0.0.0.0` | bind address |
| `HARNESS_API_PORT` | `8000` | listen port |
| `HARNESS_API_TOKEN` | unset (open) | when set, every `/api/*` request must send `Authorization: Bearer <token>` |
| `HARNESS_DATA_DIR` | `~/.trading-agent-harness` | SQLite DB + data cache root |
| `KVANTS_FORCE_SYNTHETIC` | unset | `1` forces deterministic synthetic OHLCV (offline backtests) |

The Docker Compose `api` service in `docker-compose.yml` runs the same command on port 8000 with a named volume for `/data`. Interactive OpenAPI docs are served at `/docs` (and the schema at `/openapi.json`) — both verified returning 200 on v0.1.0.

Health probe (stays open even when a token is set):

```bash
curl -s http://127.0.0.1:8124/health
```

```json
{"status":"ok","service":"trading-agent-harness","version":"0.1.0"}
```

## Authentication

With `HARNESS_API_TOKEN` set, requests without the bearer token get a 401:

```bash
curl -s http://127.0.0.1:8124/api/catalog/rsi
```

```json
{"detail":"Missing or invalid bearer token. Send 'Authorization: Bearer <HARNESS_API_TOKEN>'."}
```

```bash
curl -s -H "Authorization: Bearer docs-demo-token" http://127.0.0.1:8124/api/catalog/rsi
```

```json
{"type":"rsi","category":"indicator","label":"RSI","icon":"Activity","tier":"mvp","inputs":[{"id":"source","label":"Source","dataType":"ohlcv"}],"outputs":[{"id":"rsi","label":"RSI","dataType":"scalar"}],"params":{"period":{"type":"number","default":14,"min":2,...
```

The comparison is constant-time (`hmac.compare_digest`) and the token is read per request, so it can be set or rotated without restarting the process. Unset token = fully open server: do not expose an unauthenticated instance beyond localhost.

Errors raised by the core (`ApiError`) map to plain `{"detail": ...}` JSON with the original status code, same shape as FastAPI's `HTTPException`.

## Route reference

All routes below except `/health` live under `/api` and require the bearer token when one is configured. Response examples are real output from FastAPI's `TestClient` against v0.1.0 with `KVANTS_FORCE_SYNTHETIC=1` (trimmed where marked `...`).

| Method + path | Purpose |
|---|---|
| `GET /health` | liveness probe (always open) |
| `GET /api/catalog` | full node catalog (71 nodes, 8 categories) |
| `GET /api/catalog/{node_type}` | one node spec; 404 on unknown type |
| `GET /api/templates` | list the 16 curated templates |
| `GET /api/templates/{template_id}` | full template incl. `graph_json`; 404 on unknown id |
| `POST /api/strategies` | create a strategy (201) |
| `GET /api/strategies` | list strategies, most recently updated first |
| `GET /api/strategies/{strategy_id}` | fetch one strategy; 404 if missing |
| `PUT /api/strategies/{strategy_id}` | partial update (name / description / graph_json / meta_json) |
| `DELETE /api/strategies/{strategy_id}` | delete (204, empty body) |
| `POST /api/validate` | validate + compile a graph |
| `POST /api/backtest` | single-asset backtest |
| `POST /api/backtest/multi` | same graph across ≤60 assets |
| `POST /api/backtest/sweep` | same graph across ≤8 timeframes |
| `POST /api/walkforward` | anchored walk-forward analysis |
| `POST /api/gates/lookahead` | static look-ahead lint (graph only) |
| `POST /api/gates/sample-size` | enough out-of-sample trades? |
| `POST /api/gates/costs` | edge vs cost per trade |
| `POST /api/gates/oos-gap` | in-sample vs out-of-sample Sharpe gap |
| `POST /api/gates/leverage` | leverage × max drawdown cap |
| `POST /api/gates/significance` | statistical significance of OOS returns |
| `POST /api/gates/all` | every gate + markdown report |
| `POST /api/cost-model` | round-trip cost of one hypothetical trade |
| `GET /api/creation/affordances` | node grammar: categories, node specs, compatible edges, recipe-safe nodes |
| `POST /api/creation/compile-recipe` | compact recipe → full graph |
| `POST /api/creation/score` | metrics dict → composite quality score |
| `GET /api/creation/benchmark` | planted-edge benchmark suite (slow) |
| `POST /api/import/pine` | Pine Script v6 → graph + persisted strategy |
| `GET /api/export/pine/{strategy_id}` | graph → Pine Script v6 |

### Catalog and templates

```text
GET /api/catalog            -> 200  {"version": "1.0.0", "nodes": [ ...71 entries... ]}
GET /api/catalog/nope       -> 404  {"detail": "unknown node type: nope"}
GET /api/templates          -> 200  [{"id": "momentum-crossover", "name": "Momentum Crossover",
                                      "description": "EMA(12)/EMA(26) crossover with RSI(14) > 50 filter. ...",
                                      "asset": "BTC/USDT:USDT", "timeframe": "4h"}, ...]
GET /api/templates/momentum-crossover -> 200  {..., "graph_json": {15 nodes, 19 edges}}
```

### Strategy CRUD

`POST /api/strategies` — body: `name` (1–200 chars, required), `description`, `graph_json` (required), `meta_json`:

```json
{"name": "Docs API demo", "description": "created via TestClient", "graph_json": { ... }}
```

201:

```json
{"id": 1, "name": "Docs API demo", "description": "created via TestClient",
 "graph_json": { ... }, "meta_json": {}, "source": "api",
 "created_at": "2026-07-02T06:55:23.350304Z", "updated_at": "2026-07-02T06:55:23.350310Z"}
```

Unlike the MCP `create_strategy` tool, this endpoint does not validate the graph on write — it stores whatever you send. Validate explicitly via `POST /api/validate`. `PUT` updates only the fields you include; `DELETE` returns 204 with an empty body; unknown ids return `{"detail": "strategy 999 not found"}` with 404.

### Validation

`POST /api/validate` accepts `{"graph_json": {...}}` or a raw graph object (anything carrying a `nodes` key). Success:

```json
{"ok": true, "errors": [], "warnings": [], "compiled": {"repr": "CompiledStrategy(strategy_id='validate', ..."}}
```

Failure (empty graph):

```json
{"ok": false,
 "errors": [{"code": "NO_DATA_SOURCE", "message": "Graph has no nodes", "node_ids": [], "edge_ids": []}],
 "warnings": [],
 "next_actions": ["Fix the reported graph validation error."]}
```

### Backtests

`POST /api/backtest` — body is `harness_core.api.BacktestRequest`: `graph_json` (required), `start_date`, `end_date` (required, `YYYY-MM-DD`), `initial_capital=10000`, `fee_rate_maker=0.0002`, `fee_rate_taker=0.00055`, `include_funding=true`, `slippage_bps` (null = bar-size-aware default), `timeframe_override`, `auto_refine=false` (bar-budget trimming of very long fine-timeframe windows), plus optional stock metadata (`asset_class`, `venue`, `symbols`, `data_source`, `adjustment_mode`, `extended_hours`, `stock_session`) and `openrouter_api_key` (BYOK for a `llm-decision-review` node; without it that node approves-as-is and is counted as errored in the diagnostic). `feed_brain` and `strategy_id` are accepted for request-shape compatibility but do nothing here.

```json
{"graph_json": { ... }, "start_date": "2024-01-01", "end_date": "2024-03-31"}
```

200 (trimmed to metrics; the full payload also carries `trades`, `equity_curve`, `benchmark_curve`, `position_log`, `monthly_returns`, `validation_gate`, `zero_trade_diagnosis`, `feed_bar_counts`):

```json
{"status": "ok", "metrics": {"total_return_pct": 10.322, "sharpe_ratio": 2.399,
 "max_drawdown_pct": 5.325, "win_rate": 50.0, "trade_count": 8}}
```

`POST /api/backtest/multi` — `MultiAssetRequest`: `graph_json`, `assets` (≤60 venue symbols), `exchange`, dates, `initial_capital`, `timeframe_override`, `universe_snapshot` (frozen symbol list under the data dir; avoids survivorship bias), plus the stock metadata fields. Returns `per_asset` rows and `aggregate_metrics`:

```json
{"status": "ok", "assets_run": 2, "assets_succeeded": 2,
 "aggregate_metrics": {"total_return_pct": 9.83, "sharpe_ratio": 2.274, "max_drawdown_pct": 5.284,
  "win_rate": 56.25, "trade_count": 8.0, "benchmark_return_pct": 56.517, "alpha_pct": -46.687}}
```

(Note the honest `alpha_pct`: this run made 9.8% while buy-and-hold made 56.5%. Positive return is not edge.)

`POST /api/backtest/sweep` — `SweepRequest`: `graph_json`, `timeframes` (1–8), dates, `initial_capital`, stock metadata. Returns a result per timeframe plus `best_timeframe` / `best_sharpe`.

`POST /api/walkforward` — `WalkForwardRequest`: `graph_json`, dates, `initial_capital`, `n_segments=5` (2–20). Anchored walk-forward; the first segment is training-only, so the response reports `n_segments − 1` out-of-sample segments:

```json
{"verdict": "FAIL", "wfe": 0.0, "message": "WFE=0.00 < 0.3 — overfit", "n_segments": 2}
```

### Gates and cost model

All gate endpoints except `lookahead` take a `GateOnReportRequest`: `graph` (needed by `leverage` and `all`), `wfr` (a `WalkForwardReport.to_dict()` — `{"windows": [...]}` — see the report-shape caveat in [docs/mcp.md](./mcp.md#gate-and-cost-the-result): the `POST /api/walkforward` payload is `segments`-shaped and is read as an empty report, so gates fail closed on it), `strategy_id="ad-hoc"` (label), and thresholds `min_trades=20`, `cost_per_trade_bps=10.0`, `min_ratio=3.0`, `max_sharpe_gap=0.5`, `cap=100.0`, `min_t_stat=2.0`.

Each gate returns `{name, passed, detail, metric, remediation}`:

```text
POST /api/gates/lookahead    {"graph": {...}}
-> {"name": "lookahead", "passed": true, "detail": "No known static leak patterns (static lint only —
    does NOT prove absence of look-ahead; verify with an out-of-sample/forward re-simulation)", ...}

POST /api/gates/sample-size  {"wfr": {"windows": [...]}, "min_trades": 20}
-> {"name": "sample-size", "passed": true, "detail": "23 OOS trades across 2 windows (target ≥20)", ...}

POST /api/gates/costs        {"wfr": {"windows": [...]}, "cost_per_trade_bps": 10.0}
-> {"name": "costs", "passed": false, "detail": "Edge/cost ratio 1.70× (avg trade 17.0 bps vs cost
    10.0 bps; target ≥3.0×)", "remediation": "Raise entry threshold to filter to higher-conviction
    signals, or lower co..."}

POST /api/gates/all          {"graph": {...}, "wfr": {"windows": [...]}, "strategy_id": "docs-demo"}
-> {"passed": false, "failed_count": 3, "results": [...], "markdown": "# Gate Report — ..."}

POST /api/gates/all          {"graph": {...}}          (missing wfr)
-> 400 {"detail": "Walk-forward report required for this gate"}
```

Gates fail more often than they pass, on purpose. A failed gate is a result, not an error. Note also the units convention: `windows[].test_max_dd` is a fraction (0.09 = 9%) — the leverage gate multiplies it by 100.

`POST /api/cost-model` — `CostModelRequest`: `venue`, `asset`, `notional_usd`, `side="long"|"short"`, `hours_held=1.0`, `funding_rate_per_window=0.0001`:

```bash
curl -s -X POST http://127.0.0.1:8124/api/cost-model \
  -H "Authorization: Bearer docs-demo-token" -H "Content-Type: application/json" \
  -d '{"venue":"hyperliquid","asset":"BTC/USDT:USDT","notional_usd":5000,"side":"long","hours_held":8}'
```

```json
{"venue": "hyperliquid", "asset": "BTC/USDT:USDT", "taker_fee": 3.5, "slippage": 0.05,
 "funding": 4.0, "impact": 0.0, "total": 7.55, "per_unit_bps": 15.1, "detail": { ... }}
```

### Creation gym

```text
GET  /api/creation/affordances     -> {"schema_version": "creation-affordances-v1", "node_count": 71,
                                       "categories": {...}, "nodes": [...], "compatible_edges": [...],
                                       "recipe_safe_nodes": [...]}
POST /api/creation/compile-recipe  {"family": "trend_following", "fast_period": 12, "slow_period": 48,
                                    "asset": "ETH/USDT:USDT", "timeframe": "4h"}
                                   -> {"schema_version": "1.0.0", "nodes": [10 nodes], "edges": [12 edges]}
POST /api/creation/compile-recipe  {"family": "nope"}
                                   -> 400 {"detail": {"code": "RECIPE_INVALID",
                                           "message": "unsupported recipe family: nope"}}
POST /api/creation/score           {"oos_sharpe": 0.9, "walk_forward_efficiency": 0.6, "trade_count": 40}
                                   -> {"candidate_id": "candidate", "score": 30.47, "grade": "F",
                                       "components": {...}, "penalties": {"cost_fragile": 10.0}, ...}
GET  /api/creation/benchmark       -> {"suite": "planted_edges_v1", "case_count": 5,
                                       "top_candidate": {...}, "cases": [...]}   (slow: many backtests)
```

The scorer is deliberately harsh: a 0.9 OOS Sharpe with no cost-survival or stability evidence grades F. Supply the full evidence set if you want a fair grade.

### Pine import and export

`POST /api/import/pine` — body: `pine_script` (required), `name` (required), `description`. Persists a strategy row (`source: "api"`) and returns the import summary; constructs with no standard node become `pine-custom` nodes:

```json
{"strategy": {"id": 2, "name": "Docs Pine import"},
 "summary": {"n_standard": 7, "n_custom": 0, "reasons": [], "tunable_params": [], "rejected": [],
             "strategy_props": {"title": "Docs RSI import", "overlay": true}},
 "graph_json": { ... }}
```

Parse failures return structured 400s with position info:

```json
{"detail": {"kind": "parse_error", "line": 2, "col": 1, "message": "expected primary expression, got EOF at 2:1"}}
```

`GET /api/export/pine/{strategy_id}` — deterministic transpile to Pine v6 (the product's lint/AI-repair pipeline is not part of the standalone harness). Check `unsupported_nodes`: anything listed there is silently absent from the Pine output:

```json
{"strategy_id": 1, "filename": "Docs_API_demo.pine",
 "pine_script": "// @version=6\n...", "warnings": [], "unsupported_nodes": []}
```

## Known limits in v0.1.0

- No live trading. No deployment, order routing, or broker connectivity exists on any surface of this release.
- Stock data is read-only. The product's Alpaca fetcher is not shipped; stock-shaped graphs read pre-fetched parquet from `$HARNESS_DATA_DIR/stock-cache` (or synthetic bars under `KVANTS_FORCE_SYNTHETIC=1`). Crypto/perp data comes from CCXT public endpoints, cached as parquet.
- Stock validation gates degrade gracefully: context-dependent gates (broker/coverage tables) are dropped in the standalone build; graph-derived ones still block.
- `POST /api/walkforward` output is not directly consumable by `POST /api/gates/*` — see the report-shape caveat above.
- Single-token auth only. There are no per-user accounts, scopes, or rate limits; put a reverse proxy in front if you need them.
