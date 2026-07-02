# Configuration

The harness is configured entirely through environment variables. If a `.env`
file exists in the working directory (and `python-dotenv` is installed — it is
a declared dependency), it is loaded once, when `harness_core.config` is first
imported. Nothing requires a `.env`; plain environment variables always work.

Several variables keep a legacy `KVANTS_*` fallback name. The core of this
repo is vendored from the engine inside Kvants Studio, and vendored code keeps
its original variable names so a re-sync stays mechanical. Prefer the
`HARNESS_*` names in new setups.

## All environment variables

| Variable | Default | Read by | Purpose |
| --- | --- | --- | --- |
| `HARNESS_DATA_DIR` | `~/.trading-agent-harness` | core | writable data root (caches, DB, brains) |
| `HARNESS_DATABASE_URL` | `sqlite:///$HARNESS_DATA_DIR/harness.db` | core | SQLAlchemy database URL |
| `HARNESS_CATALOG_DIR` | packaged `harness_core/catalog/data` | core | directory holding `node-catalog.json` |
| `KVANTS_FORCE_SYNTHETIC` | unset | core (data loader) | force deterministic synthetic OHLCV, skip exchanges |
| `HARNESS_WORKSPACE` | current working directory | CLI | workspace dir for graph verbs and run artifacts (legacy `KVANTS_WORKSPACE`) |
| `HARNESS_STRATEGY_ID` | unset | CLI | default `--strategy-id` for DB-backed verbs (legacy `KVANTS_STRATEGY_ID`) |
| `HARNESS_BACKEND_URL` | unset (in-process) | CLI | route core verbs through a running `harness-api` (legacy `KVANTS_BACKEND_URL`) |
| `HARNESS_API_TOKEN` | unset (auth off) | API + CLI | bearer token: enforced by `harness-api`, attached by the CLI in backend-URL mode (legacy `KVANTS_API_TOKEN`, `KVANTS_AUTH_TOKEN`) |
| `HARNESS_API_HOST` | `0.0.0.0` | API | `harness-api` bind address |
| `HARNESS_API_PORT` | `8000` | API | `harness-api` listen port |
| `HARNESS_MCP_TOKEN` | unset | MCP | bearer token for the `--http` transport; required to bind non-loopback |
| `HARNESS_MCP_HOST` | `127.0.0.1` | MCP | HTTP bind host (default for `--host`) |
| `HARNESS_MCP_PORT` | `8010` | MCP | HTTP bind port (default for `--port`) |
| `HARNESS_MCP_LOG_LEVEL` | `info` | MCP | uvicorn log level for the HTTP transport |
| `HARNESS_MCP_ALLOWED_HOSTS` | unset | MCP | CSV extra `Host` values for tokenless loopback HTTP |
| `HARNESS_MCP_ALLOWED_ORIGINS` | unset | MCP | CSV extra `Origin` values for tokenless loopback HTTP |
| `HARNESS_MCP_USER` | `local` | MCP | label written to rows the MCP server creates |
| venue credential vars | unset | core (venue registry) | see [Venue credentials](#venue-credentials) — unused in v0.1.0 |

## Core

### HARNESS_DATA_DIR

The single writable root for everything the harness persists outside a
workspace: the SQLite database, parquet OHLCV caches, brain storage, the
signal-logger DuckDB, and the stock cache. Created (including parents) at
import time. See [Data layout](#data-layout-under-harness_data_dir).

### HARNESS_DATABASE_URL

SQLAlchemy URL for strategy rows, brain events, learning snapshots, and MCP
job records. Defaults to a SQLite file inside `HARNESS_DATA_DIR`; tables are
created lazily on first session, so there is no migration step.

Postgres works by pointing this at a `postgresql://...` URL (a legacy
`postgres://` scheme is rewritten automatically, since SQLAlchemy 2.x rejects
it). Note that no Postgres driver ships in the dependency set — install one
yourself, e.g. `pip install psycopg2-binary`. SQLite is the tested default;
use Postgres when you run `harness-api`/`harness-mcp` as a shared service and
need concurrent writers.

### HARNESS_CATALOG_DIR

Directory containing `node-catalog.json` and `strategy-json-reference.json`.
Defaults to the copy packaged inside `harness_core`. Override it only if you
are experimenting with a modified node catalog; the compiler, validator, and
CLI all resolve the catalog through this one setting, so they stay in
agreement.

### KVANTS_FORCE_SYNTHETIC

Accepted truthy values: `1`, `true`, `yes` (case-insensitive). When set, the
data loader never contacts an exchange and generates deterministic, seeded GBM
price series instead; backtests report `data_source: "synthetic_forced"`.

Use it for offline work, CI, and reproducible plumbing tests. Do not use its
output as market evidence — the series is a random walk with volatility
clustering, not history. When it is unset and a real fetch fails, the loader
falls back to synthetic data on its own and labels the run
`synthetic_fallback_<reason>`; always check `data_source` in backtest metrics.
(The variable keeps its upstream `KVANTS_` name because the data loader is
vendored code.)

## CLI (`harness`)

### HARNESS_WORKSPACE

Directory the CLI treats as "the current workspace". Falls back to
`KVANTS_WORKSPACE`, then to the current working directory; a configured path
that does not exist is ignored. The workspace is where graph verbs find
`current_graph.json` and where run artifacts land:

| File | Written by |
| --- | --- |
| `current_graph.json` | you / your agent (the default graph for graph verbs) |
| `.workspace_init.json` | `harness diff` (baseline snapshot on first call) |
| `latest_backtest.json` | `harness backtest run` / `quick-backtest` (input to `significance-test`, `factor-decompose`) |
| `LATEST_WALK_FORWARD.json` | `harness walkforward run` (input to the `gate` verbs) |
| `GATE_REPORT.md` | `harness gate all` |
| `BRAIN.md` | `harness brain append` / `milestone` (local fallback when no `--strategy-id`) |
| `node_catalog.json` | optional — if present it overrides the packaged catalog (legacy workspace layout) |

Every graph verb also accepts `--graph PATH`, so you can run fully
workspace-free.

### HARNESS_STRATEGY_ID

Default value for `--strategy-id` on verbs that operate on a database row:
`learning-report`, `learning-snapshot`, `learning-reoptimize`,
`brain facts|graph|layers`, and the DB modes of `brain show|read|append`.
Falls back to `KVANTS_STRATEGY_ID`. Handy when an agent process is dedicated
to one strategy.

### HARNESS_BACKEND_URL

By default every CLI verb runs in-process against `harness_core`. Set this (or
pass `--backend-url`) to route the core verbs — validate, backtest, gates,
cost-model, catalog, templates, creation — through a running `harness-api`
instead. Falls back to `KVANTS_BACKEND_URL`. Exit code 3 means the backend was
unreachable. All other verbs always run in-process.

### HARNESS_API_TOKEN (as read by the CLI)

In backend-URL mode the CLI sends `Authorization: Bearer <token>` using
`HARNESS_API_TOKEN`, falling back to `KVANTS_API_TOKEN`, then
`KVANTS_AUTH_TOKEN`. Irrelevant for in-process use.

## HTTP API (`harness-api`)

### HARNESS_API_HOST / HARNESS_API_PORT

Bind address and port for uvicorn. The default `0.0.0.0` bind exists for
container use (the compose `api` service depends on it); on a workstation you
may prefer `HARNESS_API_HOST=127.0.0.1`.

### HARNESS_API_TOKEN (as enforced by the API)

When set, every `/api/*` request must carry `Authorization: Bearer <token>`;
requests without it get `401`. `/health` stays open for container probes. The
token is compared in constant time and read per-request, so it can be rotated
without restarting the process. When unset, the API is completely open — set
the token before exposing it beyond localhost. Verified behavior:

```text
GET /health                      -> {"status": "ok", ...}   (no token needed)
GET /api/catalog                 -> 401
GET /api/catalog  (with bearer)  -> 200
```

## MCP server (`harness-mcp`)

The MCP server speaks stdio by default (no network, no token — it inherits
the launching user's filesystem). The variables below matter for the
`--http` streamable-HTTP transport.

### HARNESS_MCP_TOKEN

Bearer token for HTTP clients. Without it, `harness-mcp --http` refuses to
bind anything but loopback — an unauthenticated MCP server on a public
interface would hand your strategy workspace to the network. With it, every
request must send `Authorization: Bearer <token>`. `docker-compose.yml`
hard-requires this variable for the `mcp` service.

### HARNESS_MCP_HOST / HARNESS_MCP_PORT / HARNESS_MCP_LOG_LEVEL

Defaults for the `--host`, `--port`, and `--log-level` flags (`127.0.0.1`,
`8010`, `info`). The HTTP endpoint is `http://<host>:<port>/mcp`.

### HARNESS_MCP_ALLOWED_HOSTS / HARNESS_MCP_ALLOWED_ORIGINS

Comma-separated extensions to the DNS-rebinding allowlists used by the
tokenless loopback HTTP mode (localhost `Host`/`Origin` values are always
allowed). Only consulted when no token is set; with bearer auth enabled,
rebinding protection is switched off because the token already gates access
behind arbitrary hostnames and reverse proxies.

### HARNESS_MCP_USER

The harness MCP server is single-operator; this value (default `local`) only
labels the database rows the server writes (e.g. job records). It is not
authentication.

## Venue credentials

The venue registry (`harness_core/exchanges/ccxt_adapter.py`) defines
credential environment variables per venue:

| Venue | Variables |
| --- | --- |
| binance | `BINANCE_API_KEY`, `BINANCE_SECRET` |
| bybit | `BYBIT_API_KEY`, `BYBIT_SECRET` |
| okx | `OKX_API_KEY`, `OKX_SECRET`, `OKX_PASSPHRASE` |
| kucoinfutures | `KUCOIN_API_KEY`, `KUCOIN_SECRET`, `KUCOIN_PASSWORD` |
| kraken | `KRAKEN_API_KEY`, `KRAKEN_SECRET` |
| coinbase | `COINBASE_API_KEY`, `COINBASE_SECRET` |
| hyperliquid | `HYPERLIQUID_WALLET_KEY`, `HYPERLIQUID_SECRET` |
| dydx | `DYDX_WALLET_KEY`, `DYDX_SECRET` |
| gmx | `GMX_WALLET_KEY` |
| aster | `ASTER_WALLET_KEY`, `ASTER_SECRET` |
| lighter | `LIGHTER_WALLET_KEY`, `LIGHTER_SECRET` |

Be clear about what these do in v0.1.0: nothing. The helper that reads them
(`venue_credentials_from_env`) exists for the upstream live executor, and no
code path in this release calls it — historical OHLCV and funding data come
from public CCXT endpoints that need no keys, and live trading is not part of
this release. Setting these variables today has no effect; they are documented
so the registry's behavior is not a surprise.

## Data layout under HARNESS_DATA_DIR

```text
~/.trading-agent-harness/
  harness.db                     # SQLite database (default HARNESS_DATABASE_URL)
  parquet/                       # OHLCV cache fetched over CCXT
    <exchange>/
      <ASSET>_<timeframe>.parquet    # '/' and ':' in the asset become '_'
                                     # e.g. okx/BTC_USDT_USDT_1h.parquet
  brains/                        # analytic ("second") brain store
    <strategy_id>/
      brain.json
      trades.parquet
      snapshots.parquet
  signal_logger.duckdb           # signal logger database
  stock-cache/                   # read-only US-equity parquet cache (see note)
  universe_snapshots/            # <name>.json point-in-time universe files
```

Everything here is a cache or derived store except `harness.db`; deleting the
parquet directories just forces a re-fetch.

Note on `stock-cache/`: the standalone harness does not ship a stock-data
fetcher. Upstream, this cache is filled from Alpaca; here the harness can only
read a cache laid out the same way
(`stocks/<source>/<SYMBOL>/<type>/<timeframe>/<feed>/<adjustment>/<session>.parquet`)
if you pre-populate it. The related CLI verbs (`harness stock-tools ...`)
return an explicit stub error in this release. The live market-state fetchers
(`harness market-state`) are stubs too and answer with a structured 503-style
error until a data provider is wired.

## Docker compose

`docker-compose.yml` wires the same variables into the two services: both get
`HARNESS_DATA_DIR=/data` (a shared named volume), the `api` service passes
through `HARNESS_API_TOKEN` and `KVANTS_FORCE_SYNTHETIC` from your shell, and
the `mcp` service refuses to start unless `HARNESS_MCP_TOKEN` is set. See
[getting-started.md](getting-started.md#docker-compose) for the run command
and a known arm64 build issue in v0.1.0.
