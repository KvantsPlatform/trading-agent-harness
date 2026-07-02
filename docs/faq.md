# FAQ

Honest answers to the questions that come up first. For workflows see
[docs/cli.md](cli.md) and [docs/mcp.md](mcp.md); for design rationale see
[docs/architecture.md](architecture.md).

## Do I need exchange API keys?

No. Nothing in this release requires a key. Real OHLCV and funding data come
from public CCXT endpoints (no authentication), and setting
`KVANTS_FORCE_SYNTHETIC=1` removes the network entirely — every backtest then
runs against the deterministic synthetic generator. Every backtest result
carries a `data_source` field (`ccxt`, `synthetic_forced`,
`synthetic_fallback_<reason>`, ...) so you always know which data you got.

## Does it trade live?

No. v0.1.0 has no strategy-to-exchange execution path — no order router, no
runner, no deploy command. The `strategy_deployments` / `runtime_fills` /
`runtime_equity_points` tables exist in the schema (the learning loop is
built to consume live telemetry), but nothing in this release writes fills
from a real venue. Treat everything here as research tooling.

## What Python version do I need?

3.12 or newer — `requires-python = ">=3.12"` in `pyproject.toml`, driven by
the `nautilus_trader` dependency. The Docker image is `python:3.12-slim`.

## Does it run on Windows?

Untested. Development and CI run on macOS and Linux. `nautilus_trader`
ships binary wheels for major platforms, so a native install may work, but
we have not verified it — WSL2 or the provided `Dockerfile` /
`docker-compose.yml` are the paths we can vouch for.

## How heavy is the install?

Heavy. `nautilus_trader` alone is roughly 190 MB installed (it bundles a
compiled Rust core), and a full virtualenv with pandas, numpy, scipy,
pyarrow, duckdb, ccxt, and numba lands around 850 MB. Everything installs
from wheels with `pip install -e ".[dev]"`; no compiler is normally needed.

## How deterministic is the synthetic data?

Deterministic within a pinned environment. The generator
(`harness_core/engine/data_loader.py:generate_synthetic_ohlcv`) is GBM with
volatility clustering and occasional shocks, seeded with
`np.random.default_rng(42 + sha256(asset)[:4] % 10000)` — so the same
asset + timeframe + date range produces the identical series on every run,
process, and machine. We verified the bundled example backtest reproduces
bit-identical metrics (`sharpe -0.084, return -1.049%, 22 trades`) across
fresh data directories. Two caveats: NumPy does not guarantee bit-identical
`Generator` streams across major NumPy versions (the project pins
`numpy <2.2`), and walk-forward windows computed relative to "today" shift
as the calendar does — pass explicit `--start`/`--end` for frozen results.
Parameter sweeps are seeded too (Optuna `TPESampler(seed=42)`).

## Can my agent hallucinate node types?

It can try; the validator rejects it. Nodes are checked against the packaged
catalog before anything compiles:

```json
{
  "ok": false,
  "errors": [
    {
      "code": "UNKNOWN_NODE_TYPE",
      "message": "Node type(s) not in the catalog: quantum-oscillator. Check for typos (catalog uses hyphenated names like 'bollinger-bands', not 'bollinger_bands').",
      "node_ids": ["n_ema_fast"]
    }
  ]
}
```

The same applies to params and wiring: the MCP `wire_nodes` tool checks
handle compatibility, and errors come back as structured payloads agents can
read and self-correct from. This is the core bet of the harness — constrain
the grammar rather than trust the prose.

## How do I add a node type?

The catalog is data, but behavior is code — you need both:

1. Add the spec to `harness_core/catalog/data/node-catalog.json` (or point
   `HARNESS_CATALOG_DIR` at your own catalog directory). Follow an existing
   node in the same category: id, label, inputs/outputs with data types,
   params with defaults.
2. Teach the compiler (`harness_core/compiler/compiler.py`) and the runtime
   strategy (`harness_core/engine/strategy.py`) what the node does — both
   dispatch on the node `type` string. A catalog entry alone will pass
   validation but the engine will not act on it.
3. Optional: add Pine export support in `harness_core/exporters/pine_script.py`.
4. Add a test next to `tests/test_core_nodes.py` and run `pytest`.

## Why did my gate fail? Is that bad?

Failing gates is the expected default, not a malfunction — the bundled
example strategy fails 5 of 6. Each gate result includes a `remediation`
string telling the agent what to try. The six gates and their default
thresholds:

| Gate | Fails when | Default threshold |
| --- | --- | --- |
| sample-size | too few out-of-sample trades | < 20 OOS trades |
| costs | edge does not clear round-trip costs | edge/cost ratio < 3.0 (10 bps default cost) |
| oos-gap | in-sample vastly outperforms out-of-sample | IS−OOS Sharpe gap > 0.5 |
| lookahead | static leak patterns in the graph | any violation (lint only — passing does not prove absence) |
| leverage | leverage × max drawdown too explosive | product > 100 |
| significance | returns indistinguishable from noise | autocorr-corrected t < 2.0 |

Thresholds are tunable per invocation (`harness gate all --min-trades 30
--min-ratio 4`), but loosening a gate to make a strategy pass is exactly the
research fraud the gates exist to catch. A gate pass is not a profit
forecast; it is the absence of a detected failure.

## How do I persist strategies?

Two modes, by surface:

- **CLI**: file-based. Graph verbs read/write files in the workspace
  directory (cwd or `HARNESS_WORKSPACE`): `current_graph.json`,
  `latest_backtest.json`, `LATEST_WALK_FORWARD.json`, `GATE_REPORT.md`,
  `BRAIN.md`. Version them with git like any other artifact.
- **MCP and HTTP API**: database-backed. `create_strategy` / `set_graph` /
  `run_backtest` persist to the `strategies` table (with last-backtest
  summary columns), and `append_brain_note` appends to the strategy's brain
  markdown stored on the same row.

`export_strategy_json` (MCP) and `GET /api/strategies/{id}` bridge the two —
dump a DB strategy to a file and continue with the CLI, or vice versa.

## What database does it use?

SQLite, zero-config, at `~/.trading-agent-harness/harness.db` (override the
directory with `HARNESS_DATA_DIR`). Tables cover strategies, brain events,
learning snapshots, research artifacts, reoptimization runs, MCP job audit
rows, and the deployment/fill/equity schema reserved for future telemetry.
Schema is created on first use; there are no migrations in v0.1.0.

## How do I point it at Postgres?

Set `HARNESS_DATABASE_URL`:

```bash
export HARNESS_DATABASE_URL=postgresql://user:pass@host:5432/harness
```

Legacy `postgres://` URLs (as some hosts hand out) are rewritten to
`postgresql://` automatically. Note that no Postgres driver is a declared
dependency — install one yourself (e.g. `pip install psycopg2-binary`).
SQLite is the tested default; Postgres is a convenience escape hatch.

## What is the relationship to Kvants Studio?

This harness was extracted from Kvants Studio, the upstream product it grew
inside. Kvants Studio adds the parts deliberately
left out here: a visual graph editor, AI chat builders, hosted accounts, and
deployment surfaces. `harness_core` is a vendored snapshot of that product's
engine (compiler, backtest, gates, stats, creation gym, learning loop) with
the product plumbing — auth, per-user rate limits, billing — removed. Some
comments and the Pine export header still say "Kvants"; that is the lineage
showing.

## How does the vendored engine get updated?

Engine, compiler, and catalog fixes land in the upstream Kvants Studio
codebase first and are re-applied here as snapshot refreshes (the rewrite is
mechanical — module paths change, behavior does not). Practical consequences
for you: pin a release tag if you need stability, expect refreshes to arrive
as sizable commits rather than cherry-picks, and if you fork and patch
`harness_core` directly, keep your patches small and mergeable. Upstream
issues and PRs against this repo are still the right place to report engine
bugs — they get folded into the sync.

## Does the MCP server need a token?

Not over stdio (the default): the client launches `harness-mcp` as a local
subprocess and inherits your filesystem permissions. The streamable HTTP
transport (`--http`) requires `HARNESS_MCP_TOKEN` to bind anything other
than loopback — without a token it refuses non-local hosts outright, and on
loopback it enables DNS-rebinding protection instead. Same story for the
HTTP API: `HARNESS_API_TOKEN` unset means open, so set it before exposing
port 8000.

## Which exchanges can it fetch data from?

Whatever CCXT serves publicly — the default venue is per-graph
(`price-feed` node's `exchange` param, e.g. `bybit`, `binance`, `okx`),
with an automatic fallback to OKX when the requested venue is geo-blocked or
returns nothing. Fetched candles are cached as parquet under
`HARNESS_DATA_DIR` and anomalous single-bar wicks are clamped (logged, and
flagged in `data_source`) so a bad historical print cannot fire phantom
intra-bar stops. US-equity data is not fetchable in this release — the
Alpaca fetcher stayed upstream, and the stock path only reads a pre-existing
parquet cache.

## Something returned "stub" or "data required" — is that a bug?

No, it is the extraction being honest about its edges. Known stubs:
`harness market-state` (live regime/vol/funding fetchers are V1 stubs and
return a structured 503-style error), `harness hypothesis best-of-n`
(requires an LLM provider bridge that is not included), `harness stock-tools`
(Alpaca-backed, read-only cache shim), and the `mine` subcommands, which
compute statistics on arrays you supply rather than fetching history for
you. The periodic learning scheduler is also not vendored — you trigger
`learning-snapshot` / `learning-report` yourself.
