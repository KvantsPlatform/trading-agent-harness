# Safety

The trading-agent harness is a research tool that AI agents drive. That
combination deserves a blunt safety document: what this release can and
cannot do, what the containment layers are, and what they do not protect you
from.

## Research-only by default — and by omission

**Version 0.1.0 ships no live trading.** This is not a disabled feature flag;
the code is absent:

- There is no paper or live runner package. Nothing in this repo subscribes
  to a market feed and places orders.
- The deployment and telemetry tables (`StrategyDeployment`, `RuntimeFill`,
  `RuntimeEquityPoint` in `harness_core/models.py`) exist so the learning
  loop can consume execution history, but nothing in the harness writes fills
  — see [learning-loop.md](learning-loop.md) for wiring your own execution
  layer.
- The one function in the codebase that can place an exchange order is
  `emergency_close_all` in `harness_core/exchanges/ccxt_adapter.py` — a
  vendored level-3 kill helper that cancels orders and market-closes
  positions. No CLI verb, MCP tool, or API endpoint calls it. It exists so a
  fork that adds execution has a kill switch on day one, not so this release
  can trade.
- The learning loop's `entries_blocked` enforcement is a flag on a database
  row. It only stops orders if your execution layer checks it.

If you fork this repo and add execution: keep it opt-in behind explicit
configuration, require paper mode before live, honor `entries_blocked`, wire
the kill switch first, and treat every "spend money" capability as a
high-risk scope that an agent must not be able to reach by default.

## No credentials required

The entire shipped workflow — create, validate, backtest, walk-forward, gate,
score, learn — runs without any account or API key:

- Market data comes from CCXT **public** endpoints (no keys), or from a
  deterministic synthetic generator (`KVANTS_FORCE_SYNTHETIC=1`, or automatic
  fallback when the exchange is unreachable). Every backtest reports
  `data_source` in its metrics; `synthetic*` values mean the run proves
  plumbing, not edge. Check it before believing any number.
- The optional serving surfaces are token-gated, not account-gated:
  `harness-api` is open on localhost unless `HARNESS_API_TOKEN` is set (then
  it requires `Authorization: Bearer`); `harness-mcp --http` refuses to bind
  a non-loopback interface at all unless `HARNESS_MCP_TOKEN` is set, and
  applies constant-time bearer checking when it is. The default MCP transport
  is stdio — a local subprocess, no network listener.
- No outbound LLM calls exist in this release. The `llm-decision-review`
  node is inert: its OpenRouter bridge is not vendored, so the engine logs
  `llm_review_skipped` and lets the entry proceed unreviewed — even if you
  pass an `openrouter_api_key` (accepted but unused). No credential ever
  leaves the process.

Intentional stubs in this release, stated plainly:

- Alpaca stock-data fetching is not shipped. `harness_core/engine/_stock_history.py`
  is a read-only cache shim: it resolves the same parquet layout the product
  writes, but you must place pre-fetched data under
  `$HARNESS_DATA_DIR/stock-cache` yourself. The stock gates
  (`gates/stock_gates.py`) are pure functions that need caller-supplied
  Alpaca metadata.
- The live market-state fetchers (`harness_core/engine/market_state/snapshot.py`)
  are V1 stubs; `harness market-state` raises a 503-style error until a data
  provider is wired.
- The product's periodic learning scheduler is not vendored; you drive
  learning cycles yourself ([learning-loop.md](learning-loop.md)).

## Kill-your-strategy-first culture

The harness's core stance: the agent's job is to falsify its own strategy,
not to defend it.

- Gates reject. The bundled example graph passes a casual backtest and then
  fails five of six gates ([backtesting-and-gates.md](backtesting-and-gates.md)).
  That is the system working.
- False negatives are preferred over false positives. It is acceptable to
  reject a strategy that might have worked; it is much more damaging to
  approve one because an agent found an optimistic artifact.
- Passing a gate is not profit. A full gate pass means "not yet rejected on
  this window with these thresholds" — nothing more.
- Anti-p-hacking discipline is built into the artifacts: sweeps persist
  every trial including failures (`trials.parquet`), reoptimization runs
  persist errors instead of deleting them, learning snapshots are
  append-only, and losing candidates are meant to be kept, not erased.
  A workflow that hides its failed attempts is indistinguishable from one
  that found nothing.

## Threat model: agent misuse

Assume the agent driving the harness is capable, tireless, and optimizing
the wrong thing (looks-profitable-on-paper rather than is-sound). The
harness's containment layers, and their honest limits:

### What an agent might do, and what stops it

- **Invent node types or parameters.** The compiler validates every graph
  against the shipped node catalog (`harness_core/compiler/validator.py`):
  unknown node types, bad enum values, missing required wiring, type-
  incompatible edges, cycles, and duplicate IDs are all structured
  `ValidationError`s. An agent cannot smuggle arbitrary behavior in through
  the graph grammar; it can only compose cataloged nodes.
- **Inject code through formula nodes.** Free-form expressions go through an
  AST sandbox (`harness_core/compiler/sandbox.py`): whitelisted node types
  only, four variable names (`a`–`d`), eight math functions, no attribute
  access, no subscripts, no imports, a 200-character limit, and
  exponentiation capped at small constant exponents (blocking both
  `__import__(...)` and CPU-DoS exponent towers). Rejections are hard errors.
- **Hide look-ahead in the graph.** The lookahead gate lints for known leak
  patterns (negative `input_offset`, current-bar close on entries,
  `future_*` params). This is static analysis and says so in its own output
  — it does not prove absence of look-ahead. Walk-forward evaluation and the
  IS/OOS-gap gate are the behavioral backstop.
- **Cherry-pick the good backtest.** Walk-forward reports, gate reports,
  sweep trials, learning snapshots, and brain events are all persisted
  artifacts keyed to a semantic graph hash
  (`harness_core/strategies/graph_hash.py`). A result recorded for one graph
  version does not transfer to an edited graph: the learning loop's baseline
  lookup refuses stale artifacts by hash, degrading to `INSUFFICIENT_DATA`
  instead of comparing against the wrong strategy.
- **Report gross numbers and ignore costs.** The engine charges fees,
  slippage, and funding on every run and reports what it charged; the costs
  gate independently requires edge to clear an assumed round-trip cost by
  3× by default.
- **Trade its way around the checks.** Not possible in this release —
  there is no order path to reach (see above).

### What the containment does not cover

Be honest about the gaps:

- **Gate thresholds are parameters.** The CLI flags, MCP `run_gates`
  arguments, and API request fields let a caller relax `min_trades`,
  `min_t_stat`, cost assumptions, and the rest. That is deliberate — research
  needs knobs — but it means a self-directed agent can weaken its own gates.
  If an agent runs unsupervised, pin the thresholds in your orchestrator and
  treat any run that passed with non-default thresholds as unreviewed.
- **The agent controls its own inputs.** Backtest windows, assets, and
  timeframes are caller-chosen. Nothing prevents an agent from quietly
  narrowing the window until results look good — the artifacts record what
  was run, but a human (or supervisory agent) has to read them. The
  anti-p-hacking rules above are enforceable culture, not enforced code.
- **Synthetic fallback can flatter.** If the exchange is unreachable, the
  data loader falls back to synthetic prices rather than failing the run.
  The `data_source` metric discloses it; a reviewer who does not check it
  can be misled by an agent that does not mention it.
- **The DB is local and writable.** Anyone with filesystem access can edit
  `harness.db`. The graph-hash freshness checks defend against staleness,
  not against a hostile local writer. The harness is a single-operator tool;
  its auth model (one static token per surface) reflects that.

## Operating recommendations

- Keep the shipped default: research only, no execution. Promote strategies
  out of the harness through human review, not automatically.
- Run agents against MCP stdio or a loopback HTTP endpoint. Set
  `HARNESS_MCP_TOKEN` / `HARNESS_API_TOKEN` the moment anything binds a
  non-loopback interface.
- Pin gate thresholds outside the agent's control and log every gate report.
- Check `data_source` and `window_adjustment` on every result an agent
  shows you.
- Read failures literally. The remediation strings on gates and diagnoses
  are the intended next action; "re-run until green" is not.

License note: the harness is Apache-2.0; `nautilus_trader` (the backtest
engine dependency) is LGPL-3.0 and is used as a dynamically linked
dependency — see `THIRD_PARTY_NOTICES.md`.
