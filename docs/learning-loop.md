# Learning loop

The learning loop compares what a backtest promised against what execution
actually delivered, and turns the gap into a status, a recommendation, and an
enforcement flag. It is the part of the harness that keeps a strategy honest
after the gates pass.

Read this first: **this release ships no paper or live runner.** The harness
defines the telemetry tables (`RuntimeFill`, `RuntimeEquityPoint`,
`StrategyDeployment`) and everything that consumes them, but nothing in this
repo places orders or writes fills. Your own execution layer — a paper
simulator, a broker bridge, anything — must write rows into these tables for
the loop to have anything to learn from. The minimal insert is shown below.
The product's periodic learning-snapshot scheduler is also deliberately not
vendored (`harness_core/engine/learning/__init__.py` says so in its
docstring); you drive the cycle yourself: build telemetry → build report →
snapshot → enforce → optionally reoptimize.

## Research artifacts and graph-hash freshness

A `StrategyResearchArtifact` (`harness_core/models.py`) freezes what research
claimed about a specific graph version: `modeled_cost_bps`,
`modeled_slippage_bps`, `expected_return_pct`, `rolling_sharpes_json`,
`accepted_params_json`, `regime_assumptions_json`, plus provenance (`source`,
`backtest_run_id`, `walk_forward_run_id`, `status`, `created_by`).

Each artifact is keyed by `graph_hash` — `graph_fingerprint` from
`harness_core/strategies/graph_hash.py`, the first 16 hex chars of a SHA-256
over the graph's semantically meaningful state: node `id`, `type`, and params
(sorted), and edge endpoints (sorted). Node positions, edge ids,
`schema_version`, and cosmetic metadata are excluded — moving a node on a
canvas does not change the hash; changing an RSI period does.

Freshness is enforced when the loop picks its baseline
(`baseline_for_strategy` in `harness_core/engine/learning/artifacts.py`):

1. Take the latest deployment for the strategy.
2. If it points at a `research_artifact_id`, use that artifact only if it is
   `accepted`, belongs to the same strategy, and its `graph_hash` matches the
   deployment's `graph_hash`.
3. Otherwise fall back to the latest accepted artifact **for the deployment's
   graph hash**. If none exists, the baseline is `None`.

The consequence is deliberate: edit the graph after recording the artifact
and the baseline silently disappears — drift and cost calibration degrade to
`INSUFFICIENT_DATA` rather than comparing live results against a backtest of
a different strategy. Record a fresh artifact (via
`create_research_artifact`) whenever the graph changes.

## Telemetry models

Two append-only tables carry runtime truth:

- `RuntimeFill` — one row per fill. Fields the loop consumes: `side`
  (buy/sell), `direction` (long/short), `price`, `expected_price`,
  `notional_usd`, `fee_usd`, `pnl_usd` (0 on entries, realized PnL on
  closes), `is_close`, `regime` (free-form tag; enables per-regime decay
  analysis), `bar_time`. Mind the documented semantics: on an entry,
  `(side, direction)` is `(buy, long)` or `(sell, short)`; on a close it is
  `(sell, long)` or `(buy, short)` — consumers must branch on `is_close`.
- `RuntimeEquityPoint` — equity curve samples per deployment: `timestamp`,
  `equity`, `cash`, `unrealized_pnl`, `drawdown_pct`.

`build_strategy_telemetry` (`harness_core/engine/learning/telemetry.py`)
aggregates them into a `TelemetryReport`: fill and equity counts,
`runtime_return_pct` (per-deployment start vs latest equity, summed across
deployments), `realized_pnl_usd`, `realized_fee_bps` (fees over notional),
`realized_slippage_bps` (notional-weighted `fill_price` vs `expected_price`,
sign-corrected per side — you must populate `expected_price` for this to be
meaningful), and the list of closed trades with regime tags.

## Minimal insert

This is the smallest thing your execution layer must write for a full report.
It was run verbatim against a fresh harness DB (`HARNESS_DATA_DIR` pointing at
a temp dir; strategy id 1 created from `examples/graphs/ema-cross.json`):

```python
"""Minimal telemetry insert: one deployment, fills, equity points, baseline artifact."""
import json
from datetime import datetime, timedelta, timezone

from harness_core.models import (
    RuntimeEquityPoint, RuntimeFill, SessionLocal, Strategy, StrategyDeployment,
)
from harness_core.strategies.graph_hash import graph_fingerprint
from harness_core.engine.learning.artifacts import create_research_artifact

db = SessionLocal()
strategy = db.get(Strategy, 1)
graph_hash = graph_fingerprint(strategy.graph())

# 1. Baseline research artifact — what the backtest claimed this graph would do.
artifact = create_research_artifact(
    db=db, strategy_id=strategy.id, graph_hash=graph_hash,
    source="manual_backtest", modeled_cost_bps=12.0, modeled_slippage_bps=5.0,
    expected_return_pct=4.2, rolling_sharpes=[0.8, 0.6, 0.9, 0.4],
    accepted_params={"n_ema_fast.period": 12, "n_ema_slow.period": 26},
)

# 2. A deployment row pinned to the same graph hash.
dep = StrategyDeployment(
    deployment_id="dep-demo-1", strategy_id=strategy.id,
    venue="bybit", mode="paper", status="paper_active",
    research_artifact_id=artifact.id, graph_hash=graph_hash,
    graph_snapshot_json=strategy.graph_json,
)
db.add(dep)

# 3. Fills + equity from YOUR execution layer (no runner ships with the harness).
t0 = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
equity = 10_000.0
for i in range(12):
    entry_t = t0 + timedelta(days=2.5 * i)
    exit_t = entry_t + timedelta(hours=16)
    pnl = 35.0 if i % 3 else -55.0
    db.add(RuntimeFill(
        deployment_id=dep.deployment_id, symbol="BTC/USDT:USDT",
        side="buy", direction="long", quantity=0.05,
        price=50_000.0, expected_price=49_990.0, notional_usd=2_500.0,
        fee_usd=1.4, pnl_usd=0.0, reason="signal", is_close=False,
        regime="trend", bar_time=entry_t,
    ))
    db.add(RuntimeFill(
        deployment_id=dep.deployment_id, symbol="BTC/USDT:USDT",
        side="sell", direction="long", quantity=0.05,
        price=50_100.0, expected_price=50_105.0, notional_usd=2_505.0,
        fee_usd=1.4, pnl_usd=pnl, reason="take_profit", is_close=True,
        regime="trend", bar_time=exit_t,
    ))
    equity += pnl
    db.add(RuntimeEquityPoint(
        deployment_id=dep.deployment_id, timestamp=exit_t,
        equity=equity, cash=equity, unrealized_pnl=0.0, drawdown_pct=0.0,
    ))

db.commit()
```

Before the insert, `harness learning-report --strategy-id 1` returns
`overall_status: "INSUFFICIENT_DATA"` with every sub-check reporting why
(`"need both runtime and backtest return %"`, `"missing realized fees or
modeled cost"`, `"only 0 trades; need 10"`). After it:

```bash
harness learning-report --strategy-id 1
```

```json
{
  "strategy_id": 1,
  "overall_status": "FAIL",
  "recommendation": ["investigate_drift", "reoptimize"],
  "drift": {
    "runtime_return_pct": 1.156,
    "backtest_return_pct": 4.2,
    "absolute_drift_pct": 72.47,
    "status": "FAIL",
    "reason": "runtime return drifted 72% vs backtest"
  },
  "cost_calibration": {
    "realized_total_bps": 7.09,
    "modeled_total_bps": 17.0,
    "realized_to_modeled_ratio": 0.417,
    "status": "PASS",
    "reason": "realized 7.1 bps within 1.25× of modeled 17.0 bps"
  },
  "edge_decay": {
    "status": "PASS",
    "regime_conditioned": true,
    "per_regime": {"trend": {"status": "PASS", "permutation_p_value": 1.0}}
  },
  "drift_attribution": {
    "dominant_factor": "regime",
    "interpretation": "drift is 70% regime-driven (slippage 11% / cost 20% / regime 70%)"
  },
  "baseline": {"artifact_id": 1, "graph_hash": "511bc7f5c4a9c031", "source": "manual_backtest"}
}
```

(Values trimmed for width; field names are exact.)

## The three checks

`build_learning_report` (`harness_core/engine/learning/report.py`)
orchestrates three independent checks, each returning
`PASS | WARNING | FAIL | INSUFFICIENT_DATA`:

- **Drift** (`drift.py`) — cumulative runtime return vs the baseline's
  expected return: within 30 % relative gap is PASS, 30–60 % WARNING, beyond
  60 % FAIL. If rolling Sharpes are available on both sides, a distribution
  check runs first: live trailing-Sharpe mean below the 5th percentile of the
  backtest's rolling-Sharpe distribution is FAIL, below the 20th WARNING.
  `attribute_drift` then decomposes the gap into slippage / cost / regime
  shares — "regime-driven" means costs don't explain it and the market
  changed (or the backtest was wrong).
- **Cost calibration** (`costs.py`) — realized fee+slippage bps vs modeled:
  within 1.25× PASS, up to 2× WARNING, beyond 2× FAIL ("edge overstated").
  With no baseline artifact, the modeled side falls back to the venue's
  `cost_profile` from `broker_venue_catalog`
  (see [backtesting-and-gates.md](backtesting-and-gates.md)).
- **Edge decay** (`decay.py`) — splits closed-trade PnLs into older and
  recent halves; block-bootstrap CIs on each half plus a label-shuffling
  permutation test. FAIL requires statistical significance (p ≤ 0.1) *and*
  negative recent expectancy with a real deterioration; persistent
  negativity in both halves is a WARNING even without significance. Needs at
  least 10 trades per analysis. When fills carry `regime` tags the check runs
  pooled and per-regime; the worst regime status wins.

Overall status is the worst of the three, except that
`INSUFFICIENT_DATA` never outranks a check that has data. Recommendations map
mechanically: decay-FAIL → `pause_or_reduce` + `reoptimize`; drift-FAIL →
`investigate_drift` + `reoptimize`; cost-FAIL → `recalibrate_costs`;
WARNING → `monitor`; PASS → `hold`; no data → `collect_more_telemetry`.

## What INSUFFICIENT_DATA means

`INSUFFICIENT_DATA` is not a failure and not a pass — it means "do not act on
this report". Each check states its own reason:

- Drift: missing runtime return, missing baseline return, or baseline return
  of exactly 0.
- Cost calibration: no realized fees yet, or no modeled cost (no artifact
  and unknown venue).
- Edge decay: fewer than 10 closed trades in the bucket
  (`"only N trades; need 10"`), pooled or per-regime.

The common causes are: no fills written yet, `is_close` never set to true
(no closed trades), no research artifact for the deployed graph hash, or a
graph edited after the artifact was recorded (freshness rule above). The only
correct response is more telemetry or a fresh baseline — not lowering the
thresholds.

## Snapshots, enforcement, and the reopt trigger

`harness learning-snapshot --strategy-id N` builds a report and persists an
append-only `LearningSnapshot` row (status, primary recommendation,
`enforced_action`, `entries_blocked`, full report JSON), plus a `BrainEvent`
for the audit trail. Real output for the demo strategy:

```json
{
  "strategy_id": 1,
  "snapshot_id": 1,
  "enforcement": {
    "learning_status": "FAIL",
    "learning_recommendation": "investigate_drift",
    "enforced_action": "block_new_entries",
    "entries_blocked": true,
    "recommendations": ["investigate_drift", "reoptimize"]
  },
  "overall_status": "FAIL"
}
```

Enforcement is mechanical: `FAIL` → `block_new_entries`, anything else →
`allow_new_entries` (`enforcement.py`). `learning_enforce` (Python API:
`harness_core.api.learning_enforce`) applies the latest snapshot to all
active deployments, setting `entries_blocked` on the rows and logging a
`learning_enforcement` brain event; `learning_hard_block_reason` returns a
human-readable block reason while the latest snapshot is blocking. Be clear
about what this is in v0.1.0: **a flag in a table**. With no runner shipped,
nothing here intercepts orders — your execution layer must check
`entries_blocked` (or call `learning_hard_block_reason`) before opening new
positions. Closing positions is never blocked.

### Reoptimization

`harness learning-reoptimize --strategy-id N --reason drift-fail` runs a
bounded challenger pipeline (`reopt_trigger.py`): an Optuna sweep
(`--sweep-budget`, default 16 trials), then a sweep-per-fold walk-forward
(`--wf-folds` × `--trials-per-fold`), and persists the outcome as a
**candidate** research artifact. It deliberately does not touch the live
graph or the champion artifact — promotion is a separate operator or agent
decision. Real output (small budget, synthetic data):

```json
{
  "run_id": 1,
  "status": "completed",
  "reason": "drift-fail",
  "sweep_run_id": "sw_658d712c",
  "walk_forward_run_id": "wf_04f6e8df",
  "champion_artifact_id": 1,
  "candidate_artifact_id": 2,
  "result.sweep": {"n_trials_completed": 4, "best_params": {}, "best_objective": -0.523, "failed_trials": 0},
  "result.walk_forward.wfe_score": 0.187
}
```

Two honest details visible in that run: `best_params` is empty because the
example graph carries no `sweep_metadata` (nothing is tunable — the sweep
just re-ran the same graph), and the WFE of 0.19 is in the "likely overfit"
band. A completed reoptimization run is evidence, not an upgrade; a candidate
artifact with numbers like these should be discarded.

Every run is recorded as a `LearningReoptimizationRun` row with the full
sweep/walk-forward payload, and failures are persisted with the error rather
than deleted.

## Surfaces

The learning loop is exposed through the CLI (`learning-report`,
`learning-snapshot`, `learning-reoptimize`) and the Python library
(`harness_core.api`: `learning_report`, `learning_snapshot`,
`learning_snapshots`, `learning_enforce`, `learning_reoptimize`). It is not
on the HTTP API or MCP surface in v0.1.0.
