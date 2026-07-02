# Building agents on the harness

This is the doc for "I have my own AI agent — how do I point it at this thing."
The harness is the referee, not the player: it gives your agent a constrained
strategy grammar (71 nodes), a deterministic backtest engine, walk-forward
analysis, statistical gates, and a scoring model that punishes overfitting.
Your agent supplies hypotheses and mutations; the harness supplies rejection.

Two facts to internalize before wiring anything:

- **Gates reject.** Passing a gate does not mean the strategy makes money; it
  means one specific way of fooling yourself was not detected. The harness
  prefers false negatives (killing a real edge) over false positives
  (promoting a fake one).
- **There is no live trading in this release.** The harness creates,
  validates, backtests, gates, and scores. Nothing here places orders.

All commands below were run against synthetic data
(`KVANTS_FORCE_SYNTHETIC=1`) — offline, seeded, deterministic. Outputs are
real, trimmed where noted.

## The operating loop

Every integration — MCP, CLI, or library — should drive the same loop:

1. **State a falsifiable hypothesis** in one sentence, before touching the
   graph. "EMA 12/48 cross captures 1h BTC trend persistence; falsified if
   OOS Sharpe <= 0 across walk-forward windows." Record it.
2. **Build the smallest graph that expresses it.** Start from a recipe
   (`creation compile-recipe`) or a template, not from a 30-node collage.
   Simplicity is scored; complexity is penalized.
3. **Validate after every mutation.** A graph edit that isn't followed by a
   validate is a latent failure you'll misattribute later.
4. **Quick backtest** (30 days) to catch implementation errors — zero trades,
   inverted signals, sizing mistakes. A good quick-backtest result is *not*
   evidence of edge.
5. **Harden:** walk-forward over a longer window, then all six gates, then a
   significance test on the returns.
6. **Score** the candidate with the creation-gym scorer (see
   [docs/creation-gym.md](creation-gym.md)).
7. **Record** the outcome — accepted or rejected, with the reason — in the
   strategy brain.
8. **Iterate** by mutating one dimension at a time, inside a fixed budget.
   Then stop.

The same loop as CLI verbs, each of which was run to produce the outputs in
this doc (console script `harness`; from a checkout use
`PYTHONPATH=. python -m harness_cli.main` instead):

```bash
export KVANTS_FORCE_SYNTHETIC=1          # offline + deterministic
export HARNESS_WORKSPACE=/path/to/ws     # or just cd into it

harness creation compile-recipe examples/recipes/trend_following.json \
  --out $HARNESS_WORKSPACE/current_graph.json
harness graph validate
harness quick-backtest --days 30
harness backtest run --start 2024-01-01 --end 2024-06-30
harness walkforward run --start 2024-01-01 --end 2024-09-30
harness gate all
harness significance-test
```

`graph validate` on the compiled recipe:

```json
{
  "valid": true,
  "n_nodes": 10,
  "n_edges": 12,
  "warnings": []
}
```

`backtest run` returns full metrics plus diagnostics (trimmed):

```json
{
  "status": "ok",
  "metrics": {
    "total_return_pct": -1.981,
    "sharpe_ratio": -15.655,
    "trade_count": 12,
    "data_source": "synthetic_forced",
    "fill_model": "next_bar_open+1"
  },
  "zero_trade_diagnosis": {
    "category": "trades_present",
    "headline": "12 trades executed"
  },
  "saved": "/tmp/harness-docs-gym/ws/latest_backtest.json"
}
```

Note the loop artifacts: `backtest run` saves `latest_backtest.json` into the
workspace, `walkforward run` saves `LATEST_WALK_FORWARD.json`, and `gate all`
reads that report and writes `GATE_REPORT.md`. `significance-test` reads the
latest backtest returns. So the verbs chain through the workspace directory
without your agent shuttling JSON between them.

Exit codes are part of the contract: `0` success / gate passed, `1`
validation error / gate failed, `2` bad arguments or missing input, `3`
backend unreachable (only in `--backend-url` mode). An agent can branch on
exit code alone without parsing JSON.

## Wiring guide: Claude Code via MCP (stdio)

The lowest-friction path. Claude Code launches `harness-mcp` as a local
subprocess — no port, no token. Full walkthrough:
[examples/agents/claude-code/README.md](../examples/agents/claude-code/README.md).

Drop a `.mcp.json` in your project root (Claude Code auto-discovers it):

```json
{
  "mcpServers": {
    "trading-harness": {
      "command": "harness-mcp",
      "args": [],
      "env": { "KVANTS_FORCE_SYNTHETIC": "1" }
    }
  }
}
```

or register it globally:

```bash
claude mcp add trading-harness -- harness-mcp
```

The server exposes 28 tools and 5 prompts (verified against the live server
object). The loop maps to tools as:

| Loop step | MCP tools |
|---|---|
| Learn the vocabulary | `get_node_catalog`, `describe_node`, `list_templates`, `get_template` |
| Build the smallest graph | `create_strategy`, `set_graph`, `add_node`, `wire_nodes`, `set_node_param`, `creation_affordances`, `creation_compile_recipe` |
| Validate after every mutation | `validate_strategy` |
| Quick backtest | `run_backtest` (also `run_backtest_multi_asset`, `run_backtest_sweep`) |
| Harden | `run_walk_forward`, `run_gates`, `cost_model` |
| Score | `creation_score`, `creation_benchmark` |
| Record | `append_brain_note`, `get_brain` |
| Export / import | `export_pine`, `import_pine`, `export_strategy_json` |

The `harness:creation-loop` prompt packages the budgeted loop as a one-shot
instruction; `harness:design-strategy` and `harness:diagnose-backtest` cover
the build and repair flows.

**Known sharp edge (v0.1.0):** the MCP `run_walk_forward` tool returns the
*anchored* report shape (`{n_segments, wfe, verdict, segments: [...]}`), while
the report-consuming gates (`run_gates` with anything but `lookahead`)
deserialize the *rolling windows* shape (`{windows: [...], mean_oos_sharpe,
...}`) that the CLI's `harness walkforward run` produces. Feeding the anchored
dict into `run_gates` silently degrades to a zero-window report, so
sample-size, costs, and significance fail regardless of the actual result
(verified). The gates fail closed — you cannot pass by accident — but over
MCP you should read `run_walk_forward`'s `wfe` and `verdict` directly, and run
the full gate battery through the CLI (`harness walkforward run` then
`harness gate all`) or by constructing a windows-shaped report.

## Wiring guide: Claude Code via CLI (CLAUDE.md)

If you'd rather have Claude Code shell out to the `harness` CLI (useful when
the agent already lives in a repo with its own MCP servers, or when you want
exit-code-driven flow control), pin the operating rules in the project's
`CLAUDE.md`. Every command in this block was run to produce this doc:

```markdown
# Trading harness — operating rules

Build strategies with the `harness` CLI. It prints JSON to stdout;
exit 0 = pass, 1 = invalid/gate-failed, 2 = bad input. The working
directory is the strategy workspace: the graph lives in
`current_graph.json`, run artifacts are saved next to it.

- Set `KVANTS_FORCE_SYNTHETIC=1` for offline, deterministic runs.
- Learn the vocabulary first: `harness catalog list`,
  `harness describe-node <type>`, `harness templates list`.
  Never invent node types, handles, or params.
- State the hypothesis in one sentence BEFORE building. Record it:
  `harness brain milestone --type hypothesis-locked --note "..."`
  (requires a `BRAIN.md` in the workspace, or `--strategy-id`).
- After EVERY graph edit: `harness graph validate`. Exit 1 = stop
  and fix; do not backtest an invalid graph.
- Mutate params with `harness node-set <node_id> --param key=value`,
  not free-form JSON edits. Inspect with `harness summary` and
  `harness diff`.
- Sanity check: `harness quick-backtest --days 30`. This catches
  implementation errors only — it is not evidence of edge.
- Harden: `harness walkforward run --start ... --end ...`, then
  `harness gate all`, then `harness significance-test`.
- A failed gate is a block, not a suggestion. Do not shop for a
  window where it passes.
- Record every accepted AND rejected candidate:
  `harness brain milestone --type gate-fail --note "..."`.
```

## Wiring guide: Codex, Cursor, and other MCP clients

Any MCP client works — the tool surface is identical across transports. The
generic recipe lives in
[examples/agents/generic-mcp.md](../examples/agents/generic-mcp.md).

Cursor (and most JSON-configured clients) take the same shape as Claude Code:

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

Codex CLI configures MCP servers in `~/.codex/config.toml`; the equivalent
entry is:

```toml
[mcp_servers.trading-harness]
command = "harness-mcp"
args = []
env = { "KVANTS_FORCE_SYNTHETIC" = "1" }
```

(Consult your client's current docs for the exact file — the contract on the
harness side is just: launch `harness-mcp`, speak stdio.)

For remote or shared agents, run the streamable-HTTP transport instead:

```bash
HARNESS_MCP_TOKEN=change-me harness-mcp --http --port 8010
```

Endpoint: `http://127.0.0.1:8010/mcp`. With `HARNESS_MCP_TOKEN` set, every
request must carry `Authorization: Bearer <token>` — verified: an
unauthenticated POST returns `401`, the same request with the bearer header
returns `200`. Without a token the server refuses to bind anything but
loopback, so you cannot accidentally expose an open strategy workspace to
the network.

## Wiring guide: custom Python loop (harness_core)

No agent framework required — `harness_core.api` is the same transport-neutral
layer the CLI and MCP server call. This snippet was run as-is:

```python
"""Minimal custom-agent loop: recipe -> graph -> validate -> backtest -> score."""
import os

os.environ.setdefault("KVANTS_FORCE_SYNTHETIC", "1")  # offline + deterministic

from harness_core import api
from harness_core.engine.creation.recipes import compile_recipe
from harness_core.engine.creation.scoring import score_candidate

recipe = {
    "family": "trend_following",
    "asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "okx",
    "fast_period": 12, "slow_period": 48,
    "size_pct": 5, "stop_loss_pct": 3, "slippage_bps": 5,
}

graph = compile_recipe(recipe)                       # dict: {schema_version, nodes, edges}

validation = api.validate_graph_request(graph)       # {ok, errors, warnings, compiled?}
if not validation["ok"]:
    raise SystemExit(f"rejected: {validation['errors']}")

compiled = api.compile_graph(graph, strategy_id="custom-loop")  # CompiledStrategy IR

backtest = api.run_backtest(api.BacktestRequest(
    graph_json=graph, start_date="2024-01-01", end_date="2024-06-30",
))
m = backtest["metrics"]

score = score_candidate({
    "candidate_id": "tf-12-48",
    "oos_sharpe": m.get("sharpe_ratio") or 0.0,   # quick-backtest proxy, not real OOS
    "walk_forward_efficiency": 0.5,               # neutral until api.walk_forward() is run
    "parameter_stability": 0.5,                   # neutral until a param sweep is run
    "factor_residual_alpha": 0.0,                 # neutral until api.factor_decompose()
    "cost_survival": 0.5,                         # neutral until a cost-stress rerun
    "trade_count": m.get("trade_count", 0),
    "node_count": len(graph["nodes"]),
    "p_hacking_flags": 0,
})
print(compiled.strategy_id, backtest["status"], m["trade_count"],
      round(m["sharpe_ratio"], 2), score["score"], score["grade"], score["penalties"])
```

Output:

```text
custom-loop ok 12 -15.65 17.5 F {'low_trade_count': 12.0}
```

An F grade with a `low_trade_count` penalty is the system working: 12 trades
and a negative Sharpe on synthetic data is exactly what should be rejected.
The commented "neutral until" lines matter — a single quick backtest cannot
honestly estimate walk-forward efficiency, parameter stability, residual
alpha, or cost survival, so a truthful loop feeds neutral defaults until it
has run `api.walk_forward`, a parameter sweep, `api.factor_decompose`, and a
cost-stress rerun. Filling those fields with optimistic guesses is
self-p-hacking.

A complete budgeted loop with lineage tracking (9 candidates, 3 families,
single-param mutations, walk-forward for the top 2, every rejection recorded)
ships as [examples/creation_loop.py](../examples/creation_loop.py); a real run
of it is dissected in [docs/creation-gym.md](creation-gym.md).

## Seeding your agent's context

The repo ships a curated knowledge base under [knowledge/](../knowledge/) —
eight standalone markdown files, each front-mattered with `applies_to` so you
can load only what the current stage needs. Inject them into your agent's
system prompt or context window; they encode the judgment the tools can't:

| File | Feed it when |
|---|---|
| `knowledge/edge-categories.md` | Forming the hypothesis — name the edge before building |
| `knowledge/failure-modes.md` | Always — the eight ways AI-generated strategies fail |
| `knowledge/cost-awareness.md` | Sizing and timeframe choices — costs kill quietly |
| `knowledge/gate-rationale.md` | Reading a gate report — what each gate prevents |
| `knowledge/regime-taxonomy.md` | Scoping the hypothesis to a regime |
| `knowledge/venue-microstructure.md` | Choosing venue / asset / funding assumptions |
| `knowledge/strategy-pattern-references.md` | Looking for structure ideas (hypotheses, not code to copy) |
| `knowledge/pine-export-gotchas.md` | Exporting to TradingView Pine |

[examples/agents/](../examples/agents/) holds the per-client wiring examples;
[examples/recipes/](../examples/recipes/) and
[examples/graphs/](../examples/graphs/) are known-good starting artifacts your
agent can load instead of building from nothing.

## Anti-p-hacking rules

Backtest iteration is a multiple-comparisons machine: enough mutations against
one historical window will always "find" something. Enforce these rules in
your agent's instructions, not just in your intentions:

- Hypothesis before backtest. If the hypothesis changes after seeing results,
  that is a new candidate, recorded as such.
- Fixed candidate budget, declared before the run. When it's spent, the run
  ends — even if the agent "feels close."
- Fixed data windows, declared before the run. No re-running with a different
  window because the first one failed a gate.
- Fixed scoring formula. No post-hoc reweighting to flatter the winner.
- Every rejected candidate is stored with its rejection reason. Deleting
  failed attempts is falsifying the search record.
- One mutation dimension at a time. "Changed the RSI period" is auditable;
  "rewrote the graph" is not.
- Threshold tuning after seeing the final score must be recorded as a
  mutation, which spends budget.
- Separate validation and test windows; include random-walk controls in any
  benchmark you build (the shipped benchmark does — see
  [docs/creation-gym.md](creation-gym.md)).
- Never increase leverage to rescue a weak edge, and never delete risk
  controls (stop-loss, sizing caps) to improve a metric.

## The budgeted creation-run contract

Give your agent a fixed prompt, a fixed budget, and a fixed output contract.
An example contract for one run:

```json
{
  "run_id": "creation-run-001",
  "agent": "claude-code",
  "budget": {
    "max_candidates": 12,
    "max_backtests": 12,
    "max_walk_forward": 3
  },
  "windows": {
    "backtest": ["2024-01-01", "2024-06-30"],
    "walk_forward": ["2024-01-01", "2024-09-30"]
  },
  "required_outputs": [
    "affordance_snapshot",
    "candidate_lineage",
    "compiled_graphs",
    "backtest_results",
    "walk_forward_reports",
    "gate_reports",
    "scores",
    "top_candidates",
    "rejection_reasons"
  ]
}
```

Judge the run by valid-graph rate, gate pass rate, random-walk and cost-trap
rejection rate, diversity of families explored, and reproducibility with the
same seed — not by best raw return, best in-sample Sharpe, candidate volume,
or confidence in prose. Note that v0.1.0 has no persistent lineage store or
tournament runner; the contract's `candidate_lineage` is your agent's
responsibility to emit (as `examples/creation_loop.py` demonstrates).

## Reading gate failures

`harness gate all` runs six gates against the graph and the walk-forward
report and writes `GATE_REPORT.md`. Real output from the trend-following
recipe above (walk-forward 2024-01-01 to 2024-09-30, synthetic data):

```text
## Result: FAIL (3/6 gates failed)

| Gate | Status | Detail |
|---|---|---|
| sample-size | FAIL | 6 OOS trades across 6 windows (target >=20) |
| costs | FAIL | Edge/cost ratio -0.03x (avg trade -0.3 bps vs cost 10.0 bps; target >=3.0x) |
| oos-gap | PASS | IS-OOS Sharpe gap -13.88 (target <=0.50); mean OOS Sharpe 0.00 |
| lookahead | PASS | No known static leak patterns (static lint only — does NOT prove absence of look-ahead) |
| leverage | PASS | leverage 1.0x x max_dd 1.4% = 1.4 (cap 100) |
| significance | FAIL | t-stat -2.47 (autocorr-corrected, p=0.0137); target t>=2.0 (one-sided, positive edge) |
```

How to read this — as an agent instruction, not a vibe:

- **A FAIL is a block.** The candidate does not advance. The only legitimate
  responses are: fix the strategy and re-run the full harden sequence, or
  reject the candidate and record why. Re-running with a friendlier window,
  loosening `--min-trades`, or averaging away the failure are all p-hacking.
- **Each gate ships a `remediation` string** — a concrete next action ("Lower
  entry threshold or lengthen the backtest range to gather more trades"), not
  a consolation. Feed it back into the mutation step.
- **A PASS can still be weak evidence.** `oos-gap` passed here because the
  strategy was *worse* in-sample than out-of-sample (gap -13.88) — the gate
  checks overfitting direction only. `lookahead` says so itself: static lint
  does not prove absence of look-ahead. Read the `detail`, not just the flag.
- **Three passes and three fails means fail.** There is no partial credit;
  `passed: false` at the top level and exit code `1` are the whole verdict.

The rationale and default thresholds for each gate are documented in
[knowledge/gate-rationale.md](../knowledge/gate-rationale.md). Threshold
overrides exist (`--min-trades`, `--cost-bps`, `--min-ratio`, `--max-gap`,
`--cap`, `--min-t`) for legitimate research contexts — an agent loosening
them to pass a gate should be treated as a red-flag event in your run review.

## What is stubbed in this release

Honesty section. These surfaces exist but are intentionally not wired:

- **Live market-state fetchers** — `harness market-state --venue binance
  --asset BTC/USDT:USDT` returns
  `{"error": "market state stubs not wired for binance: V1 stub; production
  wiring deferred", "status_code": 503}` (real output). Bring your own data
  provider or use the `mine` verbs with caller-supplied arrays.
- **Alpaca stock data / stock tools** — `harness stock-tools ...` verbs are
  explicit stubs; stock-graph context gates degrade to graph-derived checks
  only.
- **LLM-backed hypothesis generation** — `harness hypothesis best-of-n` is a
  stub; your agent *is* the hypothesis generator here.
- **Learning-loop scheduler** — `learning-report` / `learning-snapshot` /
  `learning-reoptimize` run on demand against the local DB; there is no
  background scheduler, and without deployment telemetry they mostly report
  `INSUFFICIENT_DATA`.
- **Live trading** — does not exist in this release, full stop.
