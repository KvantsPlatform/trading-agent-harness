"""Standalone orchestration API for the trading-agent harness.

Sync, transport-neutral re-implementation of the product router orchestration,
ported nearly verbatim from ``backend/app/routers/{backtest,validation,phase1,
phase3,phase4}.py`` (plus the graph-validation helper from
``backend/app/mcp/tools/_validation.py``). This module is what harness_cli,
harness_mcp and harness_api call directly.

Deliberate deletions relative to the product routers (per the extraction plan):
- No FastAPI plumbing (``Depends``/``Header``/``Query``); plain functions.
- No auth / JWT decode, no per-user rate limits or concurrency slots.
- No brain feed / forecast refresh (``feed_brain`` is accepted for request-shape
  compatibility but ignored).
- No product persistence (claw-workspace files, HypothesisJournal gate-2,
  HypothesisBacktestLog audit rows), no engagement points, no email.
- No stock-gate DB hydration (StockInstrument / StockDataCoverage /
  AlpacaAccountSnapshot tables do not exist here).
- No async start/poll job wrapper (existed only to dodge a proxy timeout).
- No LLM best-of-N hypothesis endpoint (product AI-provider stack).

Errors are raised as :class:`ApiError` (status_code + detail) — the shape of
``fastapi.HTTPException`` without the dependency; harness_api maps it back to
HTTP, harness_cli maps it to exit codes.

Heavy imports (engine / nautilus / pandas / SQLAlchemy models) are deferred
into the function bodies so ``import harness_core.api`` stays fast.
"""
from __future__ import annotations

import copy
import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Literal

from pydantic import BaseModel, Field

from harness_core.compiler.compiler import compile_graph
from harness_core.compiler.validator import ValidationError, validate_graph
from harness_core.strategies.graph_hash import graph_fingerprint
from harness_core.strategy_metadata import apply_graph_metadata_overrides, is_stock_graph

_log = logging.getLogger(__name__)

__all__ = [
    "ApiError",
    # compiler re-exports
    "compile_graph",
    "validate_graph",
    "validate_graph_request",
    "ValidationError",
    # backtest
    "BacktestRequest",
    "FormulaBacktestRequest",
    "MultiAssetRequest",
    "SweepRequest",
    "run_backtest",
    "backtest_formula",
    "backtest_multi_asset",
    "backtest_sweep",
    # validation
    "WalkForwardRequest",
    "CrisisStressRequest",
    "walk_forward",
    "crisis_stress",
    # phase1 — cost model + gates
    "CostModelRequest",
    "GateLookaheadRequest",
    "GateOnReportRequest",
    "cost_model",
    "gate_lookahead",
    "gate_sample_size",
    "gate_costs",
    "gate_oos_gap",
    "gate_leverage",
    "gate_significance",
    "gate_all",
    # phase3 — mining / factors / universe / events / market state
    "MineAutocorrelationBody",
    "MineCondMomentBody",
    "MineRegimeCondBody",
    "MineEventResponseBody",
    "MineCrossAssetBody",
    "FactorDecomposeBody",
    "mine_autocorrelation",
    "mine_conditional_moment",
    "mine_regime_conditional",
    "mine_event_response",
    "mine_cross_asset_lag",
    "market_state",
    "universe_pit",
    "events",
    "factor_decompose",
    # phase4 — learning loop
    "ReoptRequest",
    "learning_report",
    "learning_snapshot",
    "learning_snapshots",
    "learning_enforce",
    "learning_reoptimize",
    "create_snapshot_for_strategy_id",
    # creation (lazy re-exports via __getattr__)
    "build_affordance_map",
    "compile_recipe",
    "run_creation_benchmark",
    "score_candidate",
]


class ApiError(Exception):
    """Transport-neutral error carrying an HTTP-ish status code + detail.

    Mirrors ``fastapi.HTTPException`` so the ported router bodies keep their
    exact error payloads. harness_api converts this back to HTTPException;
    harness_cli renders ``detail`` as JSON and exits non-zero.
    """

    def __init__(self, status_code: int, detail: Any) -> None:
        super().__init__(f"{status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


# ── DB session helper (phase4 only) ──────────────────────────────────────────


@contextmanager
def _session(db: Any = None) -> Iterator[Any]:
    """Yield the caller's session unchanged, or open/close a fresh one."""
    if db is not None:
        yield db
        return
    from harness_core.models import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


# ── Graph validation (ported from backend/app/mcp/tools/_validation.py) ──────


def validate_graph_request(graph: dict[str, Any]) -> dict[str, Any]:
    """Run validate_graph + compile (and, when available, the stock gates).

    Returns ``{ok, errors, warnings, ...}`` — the same payload shape the MCP
    ``validate_strategy`` tool returns.
    """
    try:
        validate_graph(graph)
        compiled = compile_graph(graph, strategy_id="validate")
    except ValidationError as exc:
        return {
            "ok": False,
            "errors": [exc.to_dict()],
            "warnings": [],
            "next_actions": ["Fix the reported graph validation error."],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "errors": [{"code": type(exc).__name__, "message": str(exc)}],
            "warnings": [],
        }

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    if is_stock_graph(graph):
        # Empty-context invocation — the standalone harness has no broker or
        # coverage tables, so context-dependent gates degrade to informational
        # and are dropped; graph-derived gates (leverage, unsupported nodes)
        # still fire as blocking. stock_gates is an optional vendored module —
        # when the build ships without it, stock graphs skip this block.
        try:
            from harness_core.engine.gates.stock_gates import validate_stock_strategy
        except Exception:  # noqa: BLE001 — module optional in the standalone build
            validate_stock_strategy = None  # type: ignore[assignment]
        if validate_stock_strategy is not None:
            report = validate_stock_strategy(
                compiled,
                instruments={},
                coverage={},
                account=None,
                capital_usd=0.0,
                mode="paper",
            )
            for issue in report.blocking:
                errors.append({"code": issue.code, "message": issue.message})
            for issue in report.warnings:
                warnings.append({"code": issue.code, "message": issue.message})

    if errors:
        return {
            "ok": False,
            "errors": errors,
            "warnings": warnings,
            "next_actions": ["Resolve the reported stock validation errors."],
        }
    return {
        "ok": True,
        "errors": [],
        "warnings": warnings,
        "compiled": compiled.to_dict() if hasattr(compiled, "to_dict") else {"repr": repr(compiled)},
    }


# ── Backtest request models (ported from backend/app/routers/backtest.py) ────


class BacktestRequest(BaseModel):
    graph_json: dict[str, Any]
    start_date: str
    end_date: str
    initial_capital: float = Field(default=10_000.0, gt=0)
    fee_rate_maker: float = 0.0002
    fee_rate_taker: float = 0.00055
    include_funding: bool = True
    slippage_bps: float | None = None  # None = bar-size-aware default in engine
    # Accepted for request-shape compatibility with the product API / MCP
    # payloads. The standalone harness has no brain feed — ignored.
    feed_brain: bool = False
    # Accepted for request-shape compatibility. Not used for persistence in
    # the standalone harness (callers may use it as a label).
    strategy_id: int | None = None
    # Per-run override of the price-feed timeframe. None = use whatever the
    # node has. Lets a caller test the same graph at different TFs without
    # editing the graph every time.
    timeframe_override: str | None = None
    # `auto_refine=True` activates the bar-count guardrail (auto_adjust_window),
    # trimming very long fine-timeframe windows. Without the flag the backtest
    # runs the FULL requested window even if it exceeds the clamp ceiling.
    auto_refine: bool = False
    # BYOK key for the llm-decision-review node, if the graph contains one
    # with run_in_backtest=on. Optional; without it the LLM call falls back
    # to approve-as-is and counts as `errored` in the llm_review_diagnostic
    # block.
    openrouter_api_key: str | None = None
    asset_class: str | None = None
    venue: str | None = None
    symbols: list[str] | None = None
    data_source: str | None = None
    adjustment_mode: str | None = None
    extended_hours: bool | None = None
    stock_session: dict[str, Any] | None = None


class FormulaBacktestRequest(BaseModel):
    formula_envelope: dict[str, Any]
    start_date: str
    end_date: str
    initial_capital: float = Field(default=10_000.0, gt=0)


class MultiAssetRequest(BaseModel):
    graph_json: dict[str, Any]
    assets: list[str] = Field(default_factory=list, min_length=0, max_length=60)
    exchange: str | None = None
    start_date: str
    end_date: str
    initial_capital: float = Field(default=10_000.0, gt=0)
    timeframe_override: str | None = None
    # When set, overrides `assets` with the symbols frozen in this snapshot
    # (a JSON file under DATA_DIR/universe_snapshots/). Removes the
    # survivorship bias of "today's top by volume" looking backward.
    universe_snapshot: str | None = None
    # Stock-aware metadata. When asset_class=='stock' the per-asset graphs
    # carry stock metadata; existing crypto/perp callers leave these unset
    # and behaviour is unchanged.
    asset_class: str | None = None
    venue: str | None = None
    data_source: str | None = None
    adjustment_mode: str | None = None
    extended_hours: bool | None = None
    stock_session: dict[str, Any] | None = None


class SweepRequest(BaseModel):
    """Run the same graph at multiple timeframes and return a result-per-TF table.

    Useful for: 'is my signal stronger at 5m or 1h?' research questions.
    Cost: each TF is a full backtest, so this scales linearly. Cap at 8 TFs.
    """

    graph_json: dict[str, Any]
    timeframes: list[str] = Field(min_length=1, max_length=8)
    start_date: str
    end_date: str
    initial_capital: float = Field(default=10_000.0, gt=0)
    # Stock-aware metadata mirror of BacktestRequest. The sweep iterates the
    # same graph across timeframes so it must apply the same stock metadata
    # overrides up-front; the per-timeframe override loop then mutates only
    # the price-feed timeframe and metadata.timeframe.
    asset_class: str | None = None
    venue: str | None = None
    symbols: list[str] | None = None
    data_source: str | None = None
    adjustment_mode: str | None = None
    extended_hours: bool | None = None
    stock_session: dict[str, Any] | None = None


# ── Graph override helpers (ported verbatim) ─────────────────────────────────


def _override_asset(graph: dict[str, Any], asset: str, exchange: str | None = None) -> dict[str, Any]:
    g = copy.deepcopy(graph)
    stock_graph = is_stock_graph(g)
    cleaned_symbol = str(asset or "").strip()
    if stock_graph:
        cleaned_symbol = cleaned_symbol.upper()
    for n in g.get("nodes", []):
        if n.get("type") == "price-feed":
            params = n.setdefault("data", {}).setdefault("params", {})
            params["asset"] = cleaned_symbol
            if stock_graph:
                params["symbol"] = cleaned_symbol
            if exchange:
                params["exchange"] = exchange
    if stock_graph:
        metadata = g.get("metadata")
        if isinstance(metadata, dict):
            metadata["symbols"] = [cleaned_symbol] if cleaned_symbol else []
    return g


def _override_timeframe(graph: dict[str, Any], timeframe: str) -> dict[str, Any]:
    g = copy.deepcopy(graph)
    for n in g.get("nodes", []):
        if n.get("type") == "price-feed":
            n.setdefault("data", {}).setdefault("params", {})["timeframe"] = timeframe
    metadata = g.get("metadata")
    if isinstance(metadata, dict):
        metadata["timeframe"] = timeframe
        stock_session = metadata.get("stock_session")
        if isinstance(stock_session, dict):
            stock_session["timeframe"] = timeframe
    return g


def _apply_backtest_metadata(graph: dict[str, Any], req: BacktestRequest) -> dict[str, Any]:
    return apply_graph_metadata_overrides(
        graph,
        asset_class=req.asset_class,
        venue=req.venue,
        symbols=req.symbols,
        data_source=req.data_source,
        adjustment_mode=req.adjustment_mode,
        extended_hours=req.extended_hours,
        stock_session=req.stock_session,
    )


def _feed_timeframe(graph: dict[str, Any]) -> str | None:
    """Read the price-feed node's `timeframe` param so we can derive
    the effective bar size for the bar-count guardrail."""
    for n in graph.get("nodes", []):
        if n.get("type") == "price-feed":
            tf = (n.get("data") or {}).get("params", {}).get("timeframe")
            if isinstance(tf, str) and tf:
                return tf
    return None


# ── Single-asset backtest ────────────────────────────────────────────────────


def run_backtest(req: BacktestRequest) -> dict[str, Any]:
    """Compile → window guardrail → engine run → window_adjustment +
    zero_trade_diagnosis. The single-asset orchestration from
    POST /api/backtest with all product side effects removed.
    """
    if "schema_version" not in req.graph_json:
        req.graph_json["schema_version"] = "1.0.0"

    graph_with_metadata = _apply_backtest_metadata(req.graph_json, req)
    graph = _override_timeframe(graph_with_metadata, req.timeframe_override) if req.timeframe_override else graph_with_metadata

    try:
        compiled = compile_graph(graph, strategy_id="backtest")
    except ValidationError as e:
        raise ApiError(status_code=400, detail=e.to_dict()) from e

    # Bar-count guardrail: only applied for auto_refine runs. Manual runs
    # honour the exact window the caller configured.
    from harness_core.engine.backtest_window import WindowAdjustment, auto_adjust_window, compute_bars

    requested_feed_tf = _feed_timeframe(req.graph_json)
    effective_tf = req.timeframe_override or requested_feed_tf or "1h"
    if req.auto_refine:
        window_adj = auto_adjust_window(req.start_date, req.end_date, effective_tf)
    else:
        bars = compute_bars(req.start_date, req.end_date, effective_tf)
        window_adj = WindowAdjustment(
            start_date=req.start_date,
            end_date=req.end_date,
            timeframe=effective_tf,
            original_bars=bars,
            adjusted_bars=bars,
            was_trimmed=False,
        )
    start_to_use = window_adj.start_date
    end_to_use = window_adj.end_date
    try:
        graph_hash_for_log = graph_fingerprint(graph)
    except Exception:  # noqa: BLE001
        graph_hash_for_log = "unknown"
    _log.info(
        "backtest effective request strategy_id=%s start=%s end=%s effective_start=%s "
        "timeframe_override=%s graph_feed_timeframe=%s effective_timeframe=%s "
        "auto_refine=%s was_trimmed=%s original_bars=%s adjusted_bars=%s graph_hash=%s",
        req.strategy_id,
        req.start_date,
        req.end_date,
        start_to_use,
        req.timeframe_override,
        requested_feed_tf,
        effective_tf,
        req.auto_refine,
        window_adj.was_trimmed,
        window_adj.original_bars,
        window_adj.adjusted_bars,
        graph_hash_for_log,
    )

    from harness_core.engine.backtest import run_backtest as _engine_run_backtest

    result = _engine_run_backtest(
        compiled,
        start_date=start_to_use,
        end_date=end_to_use,
        initial_capital=req.initial_capital,
        fee_rate_maker=req.fee_rate_maker,
        fee_rate_taker=req.fee_rate_taker,
        include_funding=req.include_funding,
        slippage_bps=req.slippage_bps,
        llm_review_api_key=req.openrouter_api_key,
    )
    payload = result.to_dict()
    payload["window_adjustment"] = {
        "was_trimmed": window_adj.was_trimmed,
        "original_bars": window_adj.original_bars,
        "adjusted_bars": window_adj.adjusted_bars,
        "original_start": req.start_date,
        "adjusted_start": window_adj.start_date,
        "end_date": window_adj.end_date,
        "timeframe": window_adj.timeframe,
        "reason": window_adj.reason,
    }

    # Interpret the engine's entry counters into a user-facing diagnosis.
    # Shown when trades==0, so the caller knows whether the strategy is too
    # restrictive vs blocked by sizing instead of seeing a silent zero.
    if result.status == "ok":
        try:
            from harness_core.engine.zero_trade_diagnosis import diagnose

            diag = diagnose(result.metrics)
            payload["zero_trade_diagnosis"] = {
                "category": diag.category,
                "headline": diag.headline,
                "detail": diag.detail,
            }
        except Exception:  # noqa: BLE001
            payload["zero_trade_diagnosis"] = None
    return payload


def backtest_formula(req: FormulaBacktestRequest) -> dict[str, Any]:
    """Formula (alpha-expression envelope) backtest — POST /api/backtest/formula."""
    envelope = req.formula_envelope or {}
    # Pre-validate the DSL so a bad envelope is a clean 400, not a 500.
    from harness_core.compiler.formula_validator import validate_formula_dsl

    check = validate_formula_dsl(envelope.get("expression", ""), envelope.get("config", {}) or {})
    if not check.get("ok"):
        raise ApiError(
            status_code=400,
            detail={"code": "FORMULA_INVALID", "message": "; ".join(check.get("errors", []))},
        )

    from harness_core.compiler.compiler import CompiledStrategy

    compiled = CompiledStrategy.from_formula(envelope)

    from harness_core.engine.backtest import run_backtest as _engine_run_backtest

    result = _engine_run_backtest(
        compiled,
        start_date=req.start_date,
        end_date=req.end_date,
        initial_capital=req.initial_capital,
    )
    return result.to_dict()


def backtest_multi_asset(req: MultiAssetRequest) -> dict[str, Any]:
    """Run the same graph across N assets — POST /api/backtest/multi-asset."""
    if "schema_version" not in req.graph_json:
        req.graph_json["schema_version"] = "1.0.0"

    from harness_core.engine.backtest import run_backtest as _engine_run_backtest

    # Apply optional stock-aware metadata overrides. When the caller didn't
    # pass anything stock-specific the request is identical to the legacy
    # crypto/perp shape.
    graph_with_metadata = apply_graph_metadata_overrides(
        req.graph_json,
        asset_class=req.asset_class,
        venue=req.venue,
        data_source=req.data_source,
        adjustment_mode=req.adjustment_mode,
        extended_hours=req.extended_hours,
        stock_session=req.stock_session,
    )

    # Survivorship gate: prefer a frozen snapshot over "current top by volume".
    # If the user passed both, the snapshot wins; if neither, accept the explicit list.
    snapshot_meta: dict[str, Any] | None = None
    assets_to_run = list(req.assets)
    if req.universe_snapshot:
        from harness_core.config import DATA_DIR
        import json as _json

        path = DATA_DIR / "universe_snapshots" / f"{req.universe_snapshot}.json"
        if not path.exists():
            raise ApiError(status_code=404, detail={"code": "SNAPSHOT_NOT_FOUND", "message": f"No snapshot {req.universe_snapshot}"})
        snap = _json.loads(path.read_text())
        assets_to_run = snap.get("symbols", [])
        snapshot_meta = {
            "snapshot_id": req.universe_snapshot,
            "captured_at": snap.get("captured_at"),
            "count": len(assets_to_run),
        }

    if not assets_to_run:
        raise ApiError(
            status_code=400,
            detail={"code": "NO_UNIVERSE", "message": "Provide either `assets` or `universe_snapshot`."},
        )

    # Survivorship warning when the snapshot is newer than the backtest start —
    # symbols in the snapshot may not have existed at backtest start, so we flag it.
    survivorship_warning: str | None = None
    if snapshot_meta and snapshot_meta.get("captured_at"):
        try:
            cap = datetime.fromisoformat(snapshot_meta["captured_at"].replace("Z", "+00:00"))
            start = datetime.fromisoformat(req.start_date)
            if cap > start:
                days = (cap - start.replace(tzinfo=cap.tzinfo) if start.tzinfo is None else cap - start).days
                survivorship_warning = (
                    f"Snapshot was captured {days} days after the backtest start_date. "
                    f"Survivorship bias may still apply for symbols that listed during the backtest window."
                )
        except Exception:
            pass

    per_asset: list[dict[str, Any]] = []
    aggregate_metrics = {
        "total_return_pct": 0.0,
        "sharpe_ratio": 0.0,
        "sortino_ratio": 0.0,
        "max_drawdown_pct": 0.0,
        "win_rate": 0.0,
        "trade_count": 0,
        "benchmark_return_pct": 0.0,
        "alpha_pct": 0.0,
    }
    successful = 0

    for asset in assets_to_run:
        graph_for_asset = _override_asset(graph_with_metadata, asset, exchange=req.exchange)
        if req.timeframe_override:
            graph_for_asset = _override_timeframe(graph_for_asset, req.timeframe_override)
        try:
            compiled = compile_graph(graph_for_asset, strategy_id=f"multi-{asset}")
        except ValidationError as e:
            per_asset.append({"asset": asset, "status": "error", "error_code": e.code, "error": e.message})
            continue
        res = _engine_run_backtest(
            compiled,
            start_date=req.start_date,
            end_date=req.end_date,
            initial_capital=req.initial_capital,
        )
        per_asset.append({
            "asset": asset,
            "status": res.status,
            "metrics": res.metrics,
            "trade_count": res.metrics.get("trade_count", 0),
            "equity_curve": res.equity_curve,
            "trades": res.trades,
            "benchmark_curve": res.benchmark_curve,
            "validation_gate": res.validation_gate,
            "error": res.error,
        })
        if res.status == "ok":
            successful += 1
            for k in aggregate_metrics:
                aggregate_metrics[k] += float(res.metrics.get(k, 0.0) or 0.0)

    if successful > 0:
        for k in aggregate_metrics:
            aggregate_metrics[k] = round(aggregate_metrics[k] / successful, 3)

    return {
        "status": "ok",
        "assets_run": len(per_asset),
        "assets_succeeded": successful,
        "aggregate_metrics": aggregate_metrics,
        "per_asset": per_asset,
        "universe_snapshot": snapshot_meta,
        "survivorship_warning": survivorship_warning,
    }


def backtest_sweep(req: SweepRequest) -> dict[str, Any]:
    """Run the same strategy across N timeframes; return Sharpe/Return/DD per TF.

    Cost: linear in len(timeframes). Capped at 8 in the Pydantic schema.
    Returns a result-per-TF table so the caller can see which timeframe
    carries the signal.
    """
    if "schema_version" not in req.graph_json:
        req.graph_json["schema_version"] = "1.0.0"

    from harness_core.engine.backtest import run_backtest as _engine_run_backtest

    sweep_graph = apply_graph_metadata_overrides(
        req.graph_json,
        asset_class=req.asset_class,
        venue=req.venue,
        symbols=req.symbols,
        data_source=req.data_source,
        adjustment_mode=req.adjustment_mode,
        extended_hours=req.extended_hours,
        stock_session=req.stock_session,
    )

    results: list[dict[str, Any]] = []
    for tf in req.timeframes:
        graph_for_tf = _override_timeframe(sweep_graph, tf)
        try:
            compiled = compile_graph(graph_for_tf, strategy_id=f"sweep-{tf}")
        except ValidationError as e:
            results.append({
                "timeframe": tf, "status": "error",
                "error_code": e.code, "error": e.message,
                "metrics": {},
            })
            continue
        res = _engine_run_backtest(
            compiled,
            start_date=req.start_date,
            end_date=req.end_date,
            initial_capital=req.initial_capital,
        )
        results.append({
            "timeframe": tf,
            "status": res.status,
            "metrics": res.metrics,
            "trade_count": res.metrics.get("trade_count", 0),
            "validation_gate": res.validation_gate,
            "error": res.error,
        })

    # Pick the best TF by Sharpe (only among successful, non-zero-trade runs).
    successful = [r for r in results if r["status"] == "ok" and (r.get("trade_count") or 0) > 0]
    best = max(
        successful,
        key=lambda r: float(r["metrics"].get("sharpe_ratio") or 0),
        default=None,
    )
    return {
        "status": "ok",
        "timeframes_run": len(results),
        "best_timeframe": best["timeframe"] if best else None,
        "best_sharpe": float(best["metrics"].get("sharpe_ratio") or 0) if best else None,
        "results": results,
    }


# ── Validation (ported from backend/app/routers/validation.py) ───────────────


class WalkForwardRequest(BaseModel):
    graph_json: dict[str, Any]
    start_date: str
    end_date: str
    initial_capital: float = Field(default=10_000.0, gt=0)
    n_segments: int = Field(default=5, ge=2, le=20)


class CrisisStressRequest(BaseModel):
    graph_json: dict[str, Any]
    initial_capital: float = Field(default=10_000.0, gt=0)
    threshold_dd_pct: float = Field(default=30.0, gt=0, le=100)


def walk_forward(req: WalkForwardRequest) -> dict[str, Any]:
    """Anchored walk-forward WFE analysis — POST /api/validation/walk-forward."""
    if "schema_version" not in req.graph_json:
        req.graph_json["schema_version"] = "1.0.0"

    try:
        compiled = compile_graph(req.graph_json, strategy_id="wf")
    except ValidationError as e:
        raise ApiError(status_code=400, detail=e.to_dict()) from e

    from harness_core.engine.validation_gate import walk_forward_analysis

    result = walk_forward_analysis(
        compiled,
        start_date=req.start_date,
        end_date=req.end_date,
        initial_capital=req.initial_capital,
        n_segments=req.n_segments,
    )
    return result.to_dict()


def crisis_stress(req: CrisisStressRequest) -> dict[str, Any]:
    """Fixed-crisis-period stress runs — POST /api/validation/crisis-stress."""
    if "schema_version" not in req.graph_json:
        req.graph_json["schema_version"] = "1.0.0"

    try:
        compiled = compile_graph(req.graph_json, strategy_id="crisis")
    except ValidationError as e:
        raise ApiError(status_code=400, detail=e.to_dict()) from e

    from harness_core.engine.validation_gate import crisis_stress as _crisis_stress

    return _crisis_stress(
        compiled,
        initial_capital=req.initial_capital,
        threshold_dd_pct=req.threshold_dd_pct,
    ).to_dict()


# ── Phase 1: cost model + gates (ported from backend/app/routers/phase1.py) ──


class CostModelRequest(BaseModel):
    venue: str
    asset: str
    notional_usd: float
    side: Literal["long", "short"] = "long"
    hours_held: float = 1.0
    funding_rate_per_window: float = 0.0001


def cost_model(req: CostModelRequest) -> dict[str, Any]:
    from harness_core.engine.costs.cost_model import round_trip_cost

    cb = round_trip_cost(
        venue=req.venue, asset=req.asset,
        notional_usd=req.notional_usd, side=req.side,
        hours_held=req.hours_held,
        entry_time=datetime.now(timezone.utc),
        funding_rate_per_window=req.funding_rate_per_window,
    )
    return {
        "venue": req.venue, "asset": req.asset,
        "taker_fee": cb.taker_fee, "slippage": cb.slippage,
        "funding": cb.funding, "impact": cb.impact,
        "total": cb.total, "per_unit_bps": cb.per_unit_bps,
        "detail": cb.detail,
    }


class GateLookaheadRequest(BaseModel):
    graph: dict[str, Any]


class GateOnReportRequest(BaseModel):
    graph: dict[str, Any] | None = None
    wfr: dict[str, Any] | None = Field(default=None, description="WalkForwardReport.to_dict()")
    strategy_id: str = "ad-hoc"
    min_trades: int = 20
    cost_per_trade_bps: float = 10.0
    min_ratio: float = 3.0
    max_sharpe_gap: float = 0.5
    cap: float = 100.0
    min_t_stat: float = 2.0


def _require_wfr(req: GateOnReportRequest) -> Any:
    from harness_core.engine.walkforward.report import WalkForwardReport

    if not req.wfr:
        raise ApiError(status_code=400, detail="Walk-forward report required for this gate")
    return WalkForwardReport.from_dict(req.wfr)


def _gate_result_to_dict(result: Any) -> dict[str, Any]:
    return {
        "name": result.name, "passed": result.passed,
        "detail": result.detail, "metric": result.metric,
        "remediation": result.remediation,
    }


def gate_lookahead(req: GateLookaheadRequest) -> dict[str, Any]:
    from harness_core.engine.gates.lookahead import gate_lookahead as _gate_lookahead

    return _gate_result_to_dict(_gate_lookahead(req.graph))


def gate_sample_size(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.sample_size import gate_sample_size as _gate_sample_size

    wfr = _require_wfr(req)
    return _gate_result_to_dict(_gate_sample_size(wfr, min_trades=req.min_trades))


def gate_costs(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.costs import gate_costs as _gate_costs

    wfr = _require_wfr(req)
    return _gate_result_to_dict(_gate_costs(wfr, cost_per_trade_bps=req.cost_per_trade_bps, min_ratio=req.min_ratio))


def gate_oos_gap(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.oos_gap import gate_oos_gap as _gate_oos_gap

    wfr = _require_wfr(req)
    return _gate_result_to_dict(_gate_oos_gap(wfr, max_sharpe_gap=req.max_sharpe_gap))


def gate_leverage(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.leverage import gate_leverage as _gate_leverage

    wfr = _require_wfr(req)
    if req.graph is None:
        raise ApiError(status_code=400, detail="graph required for leverage gate")
    return _gate_result_to_dict(_gate_leverage(req.graph, wfr, cap=req.cap))


def gate_significance(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.significance import gate_significance as _gate_significance

    wfr = _require_wfr(req)
    return _gate_result_to_dict(_gate_significance(wfr, min_t_stat=req.min_t_stat))


def gate_all(req: GateOnReportRequest) -> dict[str, Any]:
    from harness_core.engine.gates.all_gates import gate_all as _gate_all

    wfr = _require_wfr(req)
    if req.graph is None:
        raise ApiError(status_code=400, detail="graph required for gate_all")
    report = _gate_all(
        graph=req.graph, wfr=wfr, strategy_id=req.strategy_id,
        cost_per_trade_bps=req.cost_per_trade_bps,
        min_trades=req.min_trades,
        min_cost_ratio=req.min_ratio,
        max_oos_gap=req.max_sharpe_gap,
        leverage_cap=req.cap,
        min_t_stat=req.min_t_stat,
    )
    d = report.to_dict()
    d["markdown"] = report.to_markdown()
    return d


# ── Phase 3: mining / market-state / universe / events / factors ─────────────
# (ported from backend/app/routers/phase3.py; the DB existence checks and the
#  OpenRouter best-of-N hypothesis endpoint are product-only and dropped)


class MineAutocorrelationBody(BaseModel):
    returns: list[float]
    lags: list[int]


def mine_autocorrelation(body: MineAutocorrelationBody) -> dict[str, Any]:
    import pandas as pd

    from harness_core.engine.mining import compute_autocorrelation

    series = pd.Series(body.returns)
    return compute_autocorrelation(series, lags=body.lags)


class MineCondMomentBody(BaseModel):
    condition: list[bool]
    target: list[float]


def mine_conditional_moment(body: MineCondMomentBody) -> dict[str, Any]:
    import pandas as pd

    from harness_core.engine.mining import compute_conditional_moment

    df = pd.DataFrame({"cond": body.condition, "target": body.target})
    return compute_conditional_moment(df, condition_col="cond", target_col="target")


class MineRegimeCondBody(BaseModel):
    regime: str
    metric: str
    regimes: list[str]
    target: list[float]


def mine_regime_conditional(body: MineRegimeCondBody) -> dict[str, Any]:
    import pandas as pd

    from harness_core.engine.mining import compute_regime_conditional_metric

    df = pd.DataFrame({"regime": body.regimes, "target": body.target})
    return compute_regime_conditional_metric(
        df, regime=body.regime, metric=body.metric,  # type: ignore[arg-type]
        regime_col="regime", target_col="target",
    )


class MineEventResponseBody(BaseModel):
    target: list[float]
    event_indices: list[int]
    window_before: int
    window_after: int


def mine_event_response(body: MineEventResponseBody) -> dict[str, Any]:
    import pandas as pd

    from harness_core.engine.mining import compute_event_response

    df = pd.DataFrame({"target": body.target})
    return compute_event_response(
        df, target_col="target", event_indices=pd.Series(body.event_indices),
        window_before=body.window_before, window_after=body.window_after,
    )


class MineCrossAssetBody(BaseModel):
    leader: list[float]
    follower: list[float]
    lags: list[int]


def mine_cross_asset_lag(body: MineCrossAssetBody) -> dict[str, Any]:
    import pandas as pd

    from harness_core.engine.mining import compute_cross_asset_lag

    df = pd.DataFrame({"leader": body.leader, "follower": body.follower})
    return compute_cross_asset_lag(df, leader_col="leader", follower_col="follower", lags=body.lags)


def market_state(venue: str, asset: str) -> dict[str, Any]:
    """Live market-state snapshot. NOTE: the underlying fetchers are V1 stubs —
    this raises ApiError(503) until a data provider is wired."""
    from harness_core.engine.market_state.snapshot import current_market_state, market_state_to_markdown

    try:
        ms = current_market_state(venue=venue, asset=asset)
    except NotImplementedError as exc:
        raise ApiError(status_code=503, detail=f"market state stubs not wired for {venue}: {exc}")
    return {
        "venue": ms.venue, "asset": ms.asset, "timestamp": ms.timestamp.isoformat(),
        "spot_price": ms.spot_price, "perp_price": ms.perp_price, "basis_bps": ms.basis_bps,
        "realized_vol_30d": ms.realized_vol_30d, "realized_vol_percentile_1y": ms.realized_vol_percentile_1y,
        "regime": ms.regime,
        "funding_rate_current": ms.funding_rate_current, "funding_rate_8h_avg": ms.funding_rate_8h_avg,
        "open_interest_usd": ms.open_interest_usd, "next_funding_hours": ms.next_funding_hours,
        "markdown": market_state_to_markdown(ms),
    }


def universe_pit(universe_def: str, as_of: str) -> dict[str, Any]:
    from harness_core.engine.universes.point_in_time import pit_membership

    try:
        as_of_dt = datetime.fromisoformat(as_of)
        assets = pit_membership(universe_def=universe_def, as_of=as_of_dt)
    except ValueError as exc:
        raise ApiError(status_code=400, detail=str(exc))
    return {"universe_def": universe_def, "as_of": as_of, "assets": assets}


def events(
    start: str,
    end: str,
    types: str | None = None,
    impact: str | None = None,
    asset: str | None = None,
) -> dict[str, Any]:
    from harness_core.engine.events.calendar import events_in_window

    try:
        start_dt = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
        end_dt = datetime.fromisoformat(end).replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ApiError(status_code=400, detail=f"invalid date: {exc}")
    type_list = types.split(",") if types else None
    impact_list = impact.split(",") if impact else None
    found = events_in_window(start=start_dt, end=end_dt, types=type_list,
                             impact=impact_list, asset=asset)
    return {"events": found, "count": len(found)}


class FactorDecomposeBody(BaseModel):
    strategy_returns: list[float]
    factor_returns: dict[str, list[float]]


def factor_decompose(body: FactorDecomposeBody) -> dict[str, Any]:
    import numpy as np
    import pandas as pd

    from harness_core.engine.factors.decompose import decompose_returns

    y = np.asarray(body.strategy_returns, dtype=float)
    factors_df = pd.DataFrame(body.factor_returns)
    result = decompose_returns(y, factors_df)
    return {
        "factor_betas": result.factor_betas,
        "factor_pvalues": result.factor_pvalues,
        "r_squared": result.r_squared,
        "residual_alpha_sharpe": result.residual_alpha_sharpe,
        "interpretation": result.interpretation,
        "flag": result.flag,
    }


# ── Phase 4: learning loop (ported from backend/app/routers/phase4.py) ───────
# Runs against the harness models (Strategy/StrategyDeployment/RuntimeFill/
# RuntimeEquityPoint/LearningSnapshot/BrainEvent/StrategyResearchArtifact).
# The product scheduler, ownership/auth dependencies, per-user reopt slot and
# brain-facts persistence are dropped.


class ReoptRequest(BaseModel):
    reason: str = "user-request"
    initiated_by: str = "user"
    sweep_budget: int = Field(default=16, ge=4, le=64)
    wf_folds: int = Field(default=3, ge=2, le=8)
    trials_per_fold: int = Field(default=8, ge=4, le=32)


def _get_strategy_or_404(strategy_id: int, db: Any) -> Any:
    from harness_core.models import Strategy

    s = db.get(Strategy, strategy_id)
    if s is None:
        raise ApiError(status_code=404, detail=f"strategy {strategy_id} not found")
    return s


def _gather_telemetry(strategy_id: int, db: Any) -> dict[str, Any]:
    """Collect runtime telemetry from existing deployment/fill/equity tables."""
    from harness_core.engine.learning.telemetry import build_strategy_telemetry
    from harness_core.models import RuntimeEquityPoint, RuntimeFill, StrategyDeployment

    deployment_rows = (
        db.query(StrategyDeployment)
        .filter(StrategyDeployment.strategy_id == strategy_id)
        .order_by(StrategyDeployment.id.asc())
        .all()
    )
    deployments = [
        {
            "id": r.id,
            "deployment_id": r.deployment_id,
            "venue": r.venue,
            "mode": r.mode,
            "status": r.status,
            "research_artifact_id": r.research_artifact_id,
            "graph_hash": r.graph_hash,
        }
        for r in deployment_rows
    ]
    deployment_ids = [r.deployment_id for r in deployment_rows]
    fills: list[dict[str, Any]] = []
    equity_points: list[dict[str, Any]] = []
    if deployment_ids:
        fill_rows = (
            db.query(RuntimeFill)
            .filter(RuntimeFill.deployment_id.in_(deployment_ids))
            .order_by(RuntimeFill.bar_time.asc(), RuntimeFill.id.asc())
            .all()
        )
        fills = [
            {
                "side": r.side,
                "fill_price": r.price,
                "expected_price": r.expected_price if r.expected_price is not None else r.price,
                "notional": r.notional_usd,
                "fee_usd": r.fee_usd,
                "pnl": r.pnl_usd,
                "is_close": bool(r.is_close),
                "regime": r.regime,
                "ts": r.bar_time.isoformat() if r.bar_time else None,
            }
            for r in fill_rows
        ]

        equity_rows = (
            db.query(RuntimeEquityPoint)
            .filter(RuntimeEquityPoint.deployment_id.in_(deployment_ids))
            .order_by(RuntimeEquityPoint.timestamp.asc(), RuntimeEquityPoint.id.asc())
            .all()
        )
        equity_points = [
            {
                "deployment_id": r.deployment_id,
                "ts": r.timestamp.isoformat() if r.timestamp else None,
                "equity": r.equity,
            }
            for r in equity_rows
        ]

    return build_strategy_telemetry(
        strategy_id=strategy_id, deployments=deployments,
        fills=fills, equity_points=equity_points,
    ).to_dict()


def _baseline_summary(
    artifact: Any,
    baseline: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if artifact is None or baseline is None:
        return None
    rolling_sharpes = baseline.get("rolling_sharpes") or []
    return {
        "artifact_id": artifact.id,
        "graph_hash": artifact.graph_hash,
        "source": artifact.source,
        "expected_return_pct": baseline.get("return_pct"),
        "modeled_cost_bps": baseline.get("modeled_cost_bps"),
        "modeled_slippage_bps": baseline.get("modeled_slippage_bps"),
        "rolling_sharpes_count": len(rolling_sharpes),
    }


def _build_report_for_strategy(strategy_id: int, db: Any) -> dict[str, Any]:
    from harness_core.engine.learning.artifacts import baseline_for_strategy
    from harness_core.engine.learning.report import build_learning_report

    telemetry = _gather_telemetry(strategy_id, db)
    venue = None
    if telemetry.get("deployments"):
        venue = telemetry["deployments"][0].get("venue")

    artifact, baseline = baseline_for_strategy(db, strategy_id)
    report = build_learning_report(
        telemetry=telemetry,
        backtest_telemetry=baseline,
        venue=venue,
        backtest_rolling_sharpes_distribution=(
            baseline.get("rolling_sharpes") if baseline else None
        ),
    )
    report["baseline"] = _baseline_summary(artifact, baseline)
    return report


def create_snapshot_for_strategy_id(*, strategy_id: int, db: Any) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    import json

    from harness_core.engine.learning.enforcement import enforcement_from_report
    from harness_core.models import BrainEvent, LearningSnapshot

    report = _build_report_for_strategy(strategy_id, db)
    rec = report.get("recommendation") or []
    primary_rec = rec[0] if rec else "collect_more_telemetry"
    enforcement = enforcement_from_report(report)

    snapshot = LearningSnapshot(
        strategy_id=strategy_id,
        status=report.get("overall_status", "INSUFFICIENT_DATA"),
        recommendation=primary_rec,
        enforced_action=enforcement["enforced_action"],
        entries_blocked=enforcement["entries_blocked"],
        report_json=json.dumps(report, default=str),
    )
    db.add(snapshot)

    event = BrainEvent(
        strategy_id=strategy_id,
        timestamp=datetime.now(timezone.utc),
        kind="learning_snapshot",
        title=f"Learning snapshot: {report.get('overall_status')} -> {primary_rec}",
        body=json.dumps(report.get("recommendation", []), default=str),
        data_json=json.dumps({
            "status": report.get("overall_status"),
            "recommendation": rec,
            "enforcement": enforcement,
        }),
    )
    db.add(event)
    db.commit()
    db.refresh(snapshot)
    return snapshot, report, enforcement


def learning_report(strategy_id: int, db: Any = None) -> dict[str, Any]:
    """Live-vs-backtest learning report — GET /api/ai/learning/{id}/report."""
    with _session(db) as s:
        _get_strategy_or_404(strategy_id, s)
        return _build_report_for_strategy(strategy_id, s)


def learning_snapshot(strategy_id: int, db: Any = None) -> dict[str, Any]:
    """Create + persist a learning snapshot — POST /api/ai/learning/{id}/snapshot."""
    with _session(db) as s:
        _get_strategy_or_404(strategy_id, s)
        snapshot, report, enforcement = create_snapshot_for_strategy_id(strategy_id=strategy_id, db=s)
        return {
            "strategy_id": strategy_id,
            "snapshot_id": snapshot.id,
            "report": report,
            "enforcement": enforcement,
        }


def learning_snapshots(strategy_id: int, limit: int = 20, db: Any = None) -> dict[str, Any]:
    """List persisted learning snapshots — GET /api/ai/learning/{id}/snapshots."""
    from harness_core.engine.learning.enforcement import enforcement_from_snapshot

    limit = max(1, min(int(limit), 100))
    with _session(db) as s:
        _get_strategy_or_404(strategy_id, s)
        from harness_core.models import LearningSnapshot

        rows = (s.query(LearningSnapshot)
                 .filter_by(strategy_id=strategy_id)
                 .order_by(LearningSnapshot.snapshot_at.desc())
                 .limit(limit).all())
        return {
            "strategy_id": strategy_id,
            "snapshots": [
                {
                    "id": r.id, "snapshot_at": r.snapshot_at.isoformat(),
                    "status": r.status, "recommendation": r.recommendation,
                    "enforced_action": enforcement_from_snapshot(r)["enforced_action"],
                    "entries_blocked": enforcement_from_snapshot(r)["entries_blocked"],
                } for r in rows
            ],
        }


def learning_enforce(strategy_id: int, db: Any = None) -> dict[str, Any]:
    """Apply the latest snapshot's enforcement — POST /api/ai/learning/{id}/enforce."""
    from harness_core.engine.learning.enforcement import (
        apply_learning_enforcement,
        enforcement_from_snapshot,
        latest_learning_snapshot,
    )

    with _session(db) as s:
        _get_strategy_or_404(strategy_id, s)
        snapshot = latest_learning_snapshot(s, strategy_id)
        if snapshot is None:
            raise ApiError(
                status_code=409,
                detail={
                    "code": "NO_LEARNING_SNAPSHOT",
                    "message": "Create a learning snapshot before applying enforcement.",
                },
            )
        enforcement = enforcement_from_snapshot(snapshot)
        deployments_updated = apply_learning_enforcement(
            db=s,
            strategy_id=strategy_id,
            enforcement=enforcement,
            initiated_by="user",
        )
        s.commit()
        return {
            "strategy_id": strategy_id,
            "snapshot_id": snapshot.id,
            "enforcement": enforcement,
            "deployments_updated": deployments_updated,
        }


def learning_reoptimize(strategy_id: int, req: ReoptRequest | None = None, db: Any = None) -> dict[str, Any]:
    """Trigger a reoptimization sweep — POST /api/ai/learning/{id}/reoptimize."""
    from harness_core.engine.learning.reopt_trigger import trigger_reoptimization

    req = req or ReoptRequest()
    with _session(db) as s:
        strategy = _get_strategy_or_404(strategy_id, s)
        result = trigger_reoptimization(
            db_session=s,
            strategy=strategy,
            reason=req.reason,
            initiated_by=req.initiated_by,
            sweep_budget=req.sweep_budget,
            wf_folds=req.wf_folds,
            trials_per_fold=req.trials_per_fold,
        )
    return result.to_dict()


# ── Creation gym re-exports (lazy — keeps `import harness_core.api` light) ───

_CREATION_EXPORTS = {
    "build_affordance_map",
    "compile_recipe",
    "run_creation_benchmark",
    "score_candidate",
}


def __getattr__(name: str) -> Any:  # PEP 562 module-level lazy re-export
    if name in _CREATION_EXPORTS:
        from harness_core.engine import creation

        return getattr(creation, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
