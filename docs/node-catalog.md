# Node catalog

The catalog is the single source of truth for what a strategy graph may
contain. It ships inside the package at
`harness_core/catalog/data/node-catalog.json` (catalog version `1.0.0`) and
defines **71 node types across 8 categories** — 26 tier `mvp`, 45 tier
`core`.

This page is generated from that JSON. If it ever disagrees with your
installed version, the JSON wins. Agents should not read this page at
runtime at all: query the catalog directly with `harness catalog list
[--category X]` and `harness describe-node <type>` (or the MCP
`get_node_catalog` / `describe_node` tools, or `harness creation
affordances` for the whole grammar in one call) instead of guessing node
types, handle ids, or param names. Every input/output handle id and param
name below comes from the same specs those commands print — see
[cli.md](cli.md).

## Data types

Every input and output handle has a `dataType`. An edge is only valid when
the source output and target input have the same type — the validator
rejects mismatches with a `TYPE_MISMATCH` error (e.g. `scalar → boolean`).

| Type | Label | What flows |
|---|---|---|
| `ohlcv` | OHLCV Series | bar series from a data feed |
| `scalar` | Scalar Series | numeric series (indicator values, constants) |
| `boolean` | Boolean Series | true/false series (conditions, logic gates) |
| `signal` | Trade Signal | entry/exit/flip intent |
| `sized` | Sized Order | signal with position size attached |
| `guarded` | Guarded Order | sized order with risk controls attached |
| `portfolio` | Portfolio State | equity/positions snapshot |
| `execution` | Execution Result | terminal output of an order node |
| `universe` | Universe | basket of assets for cross-sectional nodes |

The types encode the standard pipeline:
`ohlcv → scalar → boolean → signal → sized → guarded → execution`,
with `portfolio` feeding sizing and risk nodes. The validator also enforces
one structural rule worth knowing up front: every strategy must contain a
`stop-loss` or `trailing-stop` node (`NO_RISK_CONTROL` otherwise).

Three signal-category nodes (`cross-sectional-momentum`,
`delta-neutral-carry`, `pairs-trade`) are self-contained: they route to
dedicated portfolio engines and have no output handles, so they do not use
the sizing/risk/execution chain.

Params are typed (`number`, `select`, `multiselect`, `boolean`, `toggle`,
`text`) with defaults, and ranges or option lists where applicable — all
listed per node below.

## Data Source (`data`) — 5 nodes

### `price-feed` — Price Feed

Tier: mvp · asset class: both

- Inputs: none
- Outputs: `ohlcv` (ohlcv)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `asset` | select | `BTC/USDT:USDT` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `DOGE/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `ARB/USDT:USDT`, `OP/USDT:USDT` |
| `timeframe` | select | `1h` | `1m`, `3m`, `5m`, `10m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `8h`, `12h`, `1d`, `3d`, `1w` |
| `exchange` | select | `okx` | `okx`, `bybit`, `binance`, `hyperliquid`, `kucoinfutures` |

### `funding-rate-feed` — Funding Rate Feed

Tier: mvp · asset class: crypto

Perp funding rate (per-interval, e.g. 0.0001=1bp/8h) as a bar-aligned scalar signal. World-2 carry. Use binance for deep history.

- Inputs: none
- Outputs: `funding` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `asset` | select | `BTC/USDT:USDT` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `DOGE/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `ARB/USDT:USDT`, `OP/USDT:USDT` |
| `exchange` | select | `binance` | `binance`, `bybit`, `okx` |

### `universe` — Universe

Tier: mvp · asset class: crypto

A basket of assets to rank cross-sectionally (World 4 / T3). Feeds a cross-sectional strategy node.

- Inputs: none
- Outputs: `universe` (universe)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `assets` | multiselect | `["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "DOGE/USDT:USDT", "AVAX/USDT:USDT", "LINK/USDT:USDT", "ARB/USDT:USDT", "OP/USDT:USDT"]` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `DOGE/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `ARB/USDT:USDT`, `OP/USDT:USDT` |
| `timeframe` | select | `1d` | `1m`, `3m`, `5m`, `10m`, `15m`, `30m`, `1h`, `2h`, `4h`, `6h`, `8h`, `12h`, `1d`, `3d`, `1w` |
| `exchange` | select | `binance` | `binance`, `bybit`, `okx` |

### `constant-value` — Constant

Tier: mvp

- Inputs: none
- Outputs: `value` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `value` | number | `0` | — |

### `portfolio-state` — Portfolio State

Tier: mvp

- Inputs: none
- Outputs: `portfolio` (portfolio)

No params.

## Indicator (`indicator`) — 31 nodes

### `sma` — SMA

Tier: mvp

- Inputs: `source` (ohlcv)
- Outputs: `sma` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `ema` — EMA

Tier: mvp

- Inputs: `source` (ohlcv)
- Outputs: `ema` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `12` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `rsi` — RSI

Tier: mvp

- Inputs: `source` (ohlcv)
- Outputs: `rsi` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 100 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low` |

### `bollinger-bands` — Bollinger Bands

Tier: mvp

- Inputs: `source` (ohlcv)
- Outputs: `upper` (scalar), `middle` (scalar), `lower` (scalar), `width` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 200 |
| `std_dev` | number | `2.0` | 0.5 to 5 (step 0.1) |

### `atr` — ATR

Tier: mvp

- Inputs: `source` (ohlcv)
- Outputs: `atr` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 100 |

### `signal-strength` — Signal Strength

Tier: core

- Inputs: `value` (scalar)
- Outputs: `strength` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `mode` | select | `absdev_from_mid` | `absdev_from_mid`, `linear_range`, `rolling_zscore` |
| `mid` | number | `50` | -1000 to 1000 (step 0.5) |
| `max_deviation` | number | `50` | 0.01 to 1000 (step 0.5) |
| `lookback` | number | `20` | 5 to 500 |

### `macd` — MACD

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `macd_line` (scalar), `signal_line` (scalar), `histogram` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `fast` | number | `12` | 2 to 100 |
| `slow` | number | `26` | 2 to 200 |
| `signal` | number | `9` | 2 to 50 |

### `stochastic` — Stochastic

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `k` (scalar), `d` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `k_period` | number | `14` | 2 to 100 |
| `d_period` | number | `3` | 1 to 20 |

### `adx` — ADX

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `adx` (scalar), `plus_di` (scalar), `minus_di` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 100 |

### `vwap` — VWAP

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `vwap` (scalar)

No params.

### `obv` — OBV

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `obv` (scalar)

No params.

### `volume-sma` — Volume SMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `vol_sma` (scalar), `vol_ratio` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 200 |

### `realised-volatility` — Realised Vol

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `vol` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `window` | number | `30` | 5 to 200 |
| `annualise` | toggle | `true` | — |

### `supertrend` — Supertrend

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `supertrend` (scalar), `direction` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `10` | 2 to 100 |
| `multiplier` | number | `3.0` | 0.5 to 10 (step 0.1) |

### `formula` — Formula

Tier: core

- Inputs: `a` (scalar), `b` (scalar) optional, `c` (scalar) optional, `d` (scalar) optional
- Outputs: `result` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `expression` | text | `(a - b) / (a + b)` | — |

### `rma` — RMA (Wilder)

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `rma` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `wma` — WMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `wma` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `vwma` — VWMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `vwma` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `hma` — HMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `hma` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `dema` — DEMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `dema` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `tema` — TEMA

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `tema` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 500 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low`, `volume` |

### `cci` — CCI

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `cci` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 200 |

### `mfi` — MFI

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `mfi` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 100 |

### `williams-r` — Williams %R

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `williams_r` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 100 |

### `roc` — ROC

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `roc` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 1 to 200 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low` |

### `momentum` — Momentum

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `momentum` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `10` | 1 to 200 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low` |

### `keltner-channel` — Keltner Channel

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `upper` (scalar), `middle` (scalar), `lower` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `ema_period` | number | `20` | 2 to 200 |
| `atr_period` | number | `10` | 2 to 100 |
| `multiplier` | number | `1.5` | 0.5 to 5 (step 0.1) |

### `donchian-channel` — Donchian Channel

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `upper` (scalar), `middle` (scalar), `lower` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 200 |

### `highest-lowest` — Highest / Lowest

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `highest` (scalar), `lowest` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `14` | 2 to 500 |
| `source_field` | select | `high` | `close`, `open`, `high`, `low` |

### `linear-regression` — LinReg

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `value` (scalar), `slope` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 5 to 200 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low` |

### `standard-deviation` — Std Dev

Tier: core

- Inputs: `source` (ohlcv)
- Outputs: `std_dev` (scalar)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `period` | number | `20` | 2 to 200 |
| `source_field` | select | `close` | `close`, `open`, `high`, `low` |

## Condition (`condition`) — 9 nodes

### `threshold-cross` — Threshold Cross

Tier: mvp

- Inputs: `value` (scalar)
- Outputs: `signal` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `direction` | select | `crosses_above` | `crosses_above`, `crosses_below`, `is_above`, `is_below` |
| `level` | number | `50` | — |

### `crossover` — Crossover

Tier: mvp

- Inputs: `fast` (scalar), `slow` (scalar)
- Outputs: `signal` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `type` | select | `cross_above` | `cross_above`, `cross_below` |

### `compare` — Compare

Tier: core

- Inputs: `a` (scalar), `b` (scalar)
- Outputs: `signal` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `operator` | select | `>` | `>`, `<`, `>=`, `<=`, `==` |

### `range-check` — Range Check

Tier: core

- Inputs: `value` (scalar)
- Outputs: `in_range` (boolean), `out_of_range` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `min_value` | number | `30` | — |
| `max_value` | number | `70` | — |

### `time-filter` — Time Filter

Tier: core

- Inputs: none
- Outputs: `active` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `hour_start` | number | `0` | 0 to 23 |
| `hour_end` | number | `23` | 0 to 23 |

### `cooldown` — Cooldown

Tier: core

- Inputs: `trigger` (boolean)
- Outputs: `filtered` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `bars` | number | `5` | 1 to 1000 |

### `confirmation` — Confirmation

Tier: core

- Inputs: `signal` (boolean)
- Outputs: `confirmed` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `bars` | number | `3` | 1 to 50 |

### `consecutive-bars` — Consecutive Bars

Tier: core

- Inputs: `trigger` (boolean)
- Outputs: `count` (scalar), `reached` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `threshold` | number | `3` | 1 to 100 |

### `slope` — Slope

Tier: core

- Inputs: `value` (scalar)
- Outputs: `rising` (boolean), `falling` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `bars` | number | `3` | 1 to 50 |

## Logic Gate (`logic`) — 4 nodes

### `and-gate` — AND

Tier: mvp

- Inputs: `a` (boolean), `b` (boolean), `c` (boolean) optional, `d` (boolean) optional
- Outputs: `result` (boolean)

No params.

### `or-gate` — OR

Tier: mvp

- Inputs: `a` (boolean), `b` (boolean), `c` (boolean) optional, `d` (boolean) optional
- Outputs: `result` (boolean)

No params.

### `not-gate` — NOT

Tier: core

- Inputs: `signal` (boolean)
- Outputs: `inverted` (boolean)

No params.

### `majority` — Majority

Tier: core

- Inputs: `a` (boolean), `b` (boolean), `c` (boolean), `d` (boolean) optional
- Outputs: `result` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `threshold` | number | `2` | 1 to 4 |

## Signal (`signal`) — 8 nodes

### `cross-sectional-momentum` — Cross-Sectional Momentum

Tier: mvp · asset class: crypto

Rank the universe by a factor (trailing return / low-vol / multi-factor composite / short-term reversal / perp funding); long the top_n, short the bottom_n (market-neutral), rebalance every rebalance_bars. Routes to the cross-sectional portfolio engine. factor='funding' is the carry cross-section — rank by trailing funding, long the cheapest-funded / short the richest, and the funding cashflow is harvested into the P&L. liquidity_top_k>0 → dynamic point-in-time universe: only the K most-liquid names are eligible each rebalance (survivorship-free).

- Inputs: `universe` (universe)
- Outputs: none

| Param | Type | Default | Range / options |
|---|---|---|---|
| `lookback` | number | `30` | 2 to 365 |
| `top_n` | number | `3` | 1 to 50 |
| `bottom_n` | number | `3` | 0 to 50 |
| `rebalance_bars` | number | `7` | 1 to 90 |
| `market_neutral` | boolean | `true` | — |
| `liquidity_top_k` | number | `0` | 0 to 50 |
| `factor` | select | `momentum` | `momentum`, `low_vol`, `multi`, `reversal`, `funding`, `carry_momentum` |

### `delta-neutral-carry` — Delta-Neutral Carry

Tier: mvp · asset class: crypto

Long spot + short perp of the same asset (two legs) to collect funding delta-neutral. Held when funding is above entry_funding_bps. Routes to the two-leg carry engine (World 2 / T2).

- Inputs: none
- Outputs: none

| Param | Type | Default | Range / options |
|---|---|---|---|
| `asset` | select | `BTC/USDT:USDT` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `DOGE/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `ARB/USDT:USDT`, `OP/USDT:USDT` |
| `exchange` | select | `binance` | `binance`, `bybit`, `okx` |
| `timeframe` | select | `8h` | `8h`, `4h`, `1h`, `1d` |
| `entry_funding_bps` | number | `0` | -50 to 100 |
| `gross_exposure` | number | `1.0` | 0.1 to 4.0 |

### `pairs-trade` — Pairs Trade (Relative Value)

Tier: mvp · asset class: crypto

Long A / short B on spread (log A/B) z-score mean-reversion. Short the spread when z>=entry_z, long when z<=-entry_z, flat when |z|<=exit_z. Two-leg relative-value engine (World 3).

- Inputs: none
- Outputs: none

| Param | Type | Default | Range / options |
|---|---|---|---|
| `asset_a` | select | `ETH/USDT:USDT` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `XRP/USDT:USDT`, `DOGE/USDT:USDT`, `ADA/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `LTC/USDT:USDT`, `BCH/USDT:USDT`, `DOT/USDT:USDT`, `ATOM/USDT:USDT`, `UNI/USDT:USDT`, `NEAR/USDT:USDT` |
| `asset_b` | select | `BTC/USDT:USDT` | `BTC/USDT:USDT`, `ETH/USDT:USDT`, `SOL/USDT:USDT`, `XRP/USDT:USDT`, `DOGE/USDT:USDT`, `ADA/USDT:USDT`, `AVAX/USDT:USDT`, `LINK/USDT:USDT`, `LTC/USDT:USDT`, `BCH/USDT:USDT`, `DOT/USDT:USDT`, `ATOM/USDT:USDT`, `UNI/USDT:USDT`, `NEAR/USDT:USDT` |
| `exchange` | select | `binance` | `binance`, `bybit`, `okx` |
| `timeframe` | select | `1d` | `1d`, `4h`, `8h`, `1h` |
| `lookback` | number | `30` | 5 to 200 |
| `entry_z` | number | `2.0` | 0.5 to 5.0 |
| `exit_z` | number | `0.5` | 0.0 to 3.0 |
| `gross_exposure` | number | `1.0` | 0.1 to 4.0 |

### `entry-long` — Entry Long

Tier: mvp

- Inputs: `trigger` (boolean), `qty` (scalar), `limit_price` (scalar), `stop_price` (scalar)
- Outputs: `signal` (signal)

No params.

### `entry-short` — Entry Short

Tier: mvp

- Inputs: `trigger` (boolean), `qty` (scalar), `limit_price` (scalar), `stop_price` (scalar)
- Outputs: `signal` (signal)

No params.

### `exit-long` — Exit Long

Tier: mvp

- Inputs: `trigger` (boolean), `qty` (scalar)
- Outputs: `signal` (signal)

No params.

### `exit-short` — Exit Short

Tier: mvp

- Inputs: `trigger` (boolean), `qty` (scalar)
- Outputs: `signal` (signal)

No params.

### `flip-position` — Flip Position

Tier: core

- Inputs: `long_trigger` (boolean), `short_trigger` (boolean)
- Outputs: `signal` (signal)

No params.

## Position Sizing (`sizing`) — 4 nodes

### `fixed-percentage` — Fixed % Sizing

Tier: mvp

- Inputs: `signal` (signal), `portfolio` (portfolio), `strength` (scalar) optional
- Outputs: `order` (sized)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `size_pct` | number | `20` | 0.1 to 100 (step 0.1) |
| `leverage` | number | `3` | 1 to 20 |
| `min_size_factor` | number | `0.5` | 0.0 to 1.0 (step 0.05) |

### `atr-based-sizing` — ATR Sizing

Tier: mvp

- Inputs: `signal` (signal), `atr` (scalar), `portfolio` (portfolio)
- Outputs: `order` (sized)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `risk_pct` | number | `1.5` | 0.1 to 10 (step 0.1) |
| `atr_multiplier` | number | `2.0` | 0.5 to 10 (step 0.1) |
| `leverage` | number | `3` | 1 to 20 |

### `volatility-target` — Vol Target

Tier: core

- Inputs: `signal` (signal), `volatility` (scalar), `portfolio` (portfolio)
- Outputs: `order` (sized)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `target_vol` | number | `20` | 1 to 100 |
| `leverage` | number | `1` | 1 to 20 |

### `fixed-amount` — Fixed $ Amount

Tier: core

- Inputs: `signal` (signal), `portfolio` (portfolio)
- Outputs: `order` (sized)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `amount_usd` | number | `1000` | 1 to 10000000 |
| `leverage` | number | `1` | 1 to 20 |

## Risk Control (`risk`) — 8 nodes

### `stop-loss` — Stop Loss

Tier: mvp · **mandatory in every graph**

- Inputs: `order` (sized), `price` (ohlcv), `stop_price` (scalar), `long_stop_price` (scalar), `short_stop_price` (scalar), `loss_ticks` (scalar), `long_loss_ticks` (scalar), `short_loss_ticks` (scalar)
- Outputs: `guarded` (guarded)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `type` | select | `fixed_pct` | `fixed_pct`, `atr_based`, `trailing_pct`, `trailing_atr`, `pine_price`, `pine_ticks` |
| `distance` | number | `3` | 0.1 to 50 (step 0.1) |
| `atr_multiplier` | number | `2` | 0.5 to 10 (step 0.1) |
| `activate_after_pct` | number | `1.5` | 0 to 50 (step 0.1) |

### `take-profit` — Take Profit

Tier: mvp

- Inputs: `order` (guarded), `price` (ohlcv), `take_profit_price` (scalar), `long_take_profit_price` (scalar), `short_take_profit_price` (scalar), `profit_ticks` (scalar), `long_profit_ticks` (scalar), `short_profit_ticks` (scalar)
- Outputs: `guarded` (guarded)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `type` | select | `fixed_pct` | `fixed_pct`, `r_multiple`, `volatility_scaled`, `pine_price`, `pine_ticks` |
| `distance` | number | `6` | 0.1 to 100 (step 0.1) |
| `r_multiple` | number | `2` | 0.5 to 10 (step 0.1) |
| `vol_multiplier` | number | `1.5` | 0.1 to 10 (step 0.1) |

### `time-exit` — Time Exit

Tier: core

- Inputs: `order` (guarded)
- Outputs: `guarded` (guarded)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `max_bars` | number | `24` | 1 to 1000 (step 1) |

### `llm-decision-review` — LLM Decision Review

Tier: core

- Inputs: `order` (guarded), `context_a` (scalar) optional, `context_b` (scalar) optional, `context_c` (scalar) optional, `context_d` (scalar) optional
- Outputs: `guarded` (guarded)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `enabled` | select | `on` | `on`, `off` |
| `model` | select | — | (empty), `anthropic/claude-sonnet-4.6`, `anthropic/claude-3.5-haiku`, `openai/gpt-4o`, `openai/gpt-4o-mini`, `deepseek/deepseek-chat`, `google/gemini-2.5-flash` |
| `mode` | select | `advise_block_modify` | `advise_only`, `advise_and_modify`, `advise_block_modify` |
| `run_in_backtest` | select | `off` | `on`, `off` |
| `max_calls_per_run` | number | `50` | 1 to 500 (step 1) |
| `temperature` | number | `0` | 0 to 1 (step 0.05) |

### `trailing-stop` — Trailing Stop

Tier: core

- Inputs: `order` (guarded), `price` (ohlcv), `trail_points` (scalar), `trail_offset` (scalar)
- Outputs: `guarded` (guarded)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `type` | select | `fixed_pct` | `fixed_pct`, `pine_ticks` |
| `trail_pct` | number | `2` | 0.1 to 50 (step 0.1) |
| `activation_pct` | number | `1` | 0 to 50 (step 0.1) |

### `max-drawdown-limit` — Max Drawdown

Tier: core

- Inputs: `portfolio` (portfolio)
- Outputs: `active` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `max_dd_pct` | number | `10` | 1 to 50 (step 0.5) |
| `action` | select | `halt_new_trades` | `halt_new_trades`, `close_all`, `reduce_50pct` |

### `max-positions` — Max Positions

Tier: core

- Inputs: `portfolio` (portfolio)
- Outputs: `can_trade` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `max_count` | number | `3` | 1 to 20 |

### `max-exposure` — Max Exposure

Tier: core

- Inputs: `portfolio` (portfolio)
- Outputs: `can_trade` (boolean)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `max_gross_pct` | number | `100` | 1 to 500 |

## Execution (`execution`) — 2 nodes

### `market-order` — Market Order

Tier: mvp

- Inputs: `order` (guarded)
- Outputs: `execution` (execution)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `slippage_bps` | number | `5` | 0 to 100 (step 0.5) |

### `limit-order` — Limit Order

Tier: core

- Inputs: `order` (guarded), `price` (ohlcv)
- Outputs: `execution` (execution)

| Param | Type | Default | Range / options |
|---|---|---|---|
| `offset_bps` | number | `10` | 0 to 200 (step 0.5) |
| `timeout_bars` | number | `3` | 1 to 50 |
