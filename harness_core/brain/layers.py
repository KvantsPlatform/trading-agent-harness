"""Mirror, Gatekeeper, Memory layers — the three operational layers from the QuantSwarm whitepaper."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pandas as pd
from sqlalchemy.orm import Session

from harness_core.brain.brain import record_brain_event
from harness_core.brain.components import FullBrain, MIN_TRADES_FOR_STATS, compute_full_brain
from harness_core.brain.regime import detect_regime
from harness_core.brain.storage import (
    append_snapshot,
    append_trades,
    live_trade_exists,
    load_brain_json,
    load_snapshots,
    load_trades,
    save_brain_json,
)


# ─────────────────────────────────────────────────────────────────────────────
# MIRROR — real-time sensory input
# ─────────────────────────────────────────────────────────────────────────────

def mirror_snapshot(
    strategy_id: int,
    *,
    price_df: pd.DataFrame | None = None,
    equity: float = 0.0,
    open_positions: list[dict] | None = None,
    graph_meta: dict | None = None,
) -> dict[str, Any]:
    """Snapshot the agent's current portfolio + market state. The Brain ingests this."""
    open_positions = open_positions or []
    graph_meta = graph_meta or {}

    regime_reading = (
        detect_regime(price_df).to_dict()
        if price_df is not None and len(price_df) > 0
        else {
            "regime": "unknown",
            "vol_annualised": 0.0,
            "trend_strength": 0.0,
            "return_persistence": 0.0,
            "return_60bar": 0.0,
            "confidence": 0.0,
        }
    )

    notional = sum(abs(p.get("quantity", 0) * p.get("mark_price", 0)) for p in open_positions)
    gross_exposure_pct = (notional / equity * 100) if equity > 0 else 0
    n_open = len(open_positions)

    snapshot = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "regime": regime_reading["regime"],
        "vol_annualised": regime_reading["vol_annualised"],
        "trend_strength": regime_reading["trend_strength"],
        "return_persistence": regime_reading["return_persistence"],
        "equity": equity,
        "n_open_positions": n_open,
        "gross_exposure_pct": gross_exposure_pct,
        "asset": graph_meta.get("asset"),
        "exchange": graph_meta.get("exchange"),
    }
    append_snapshot(strategy_id, snapshot)
    return snapshot


# ─────────────────────────────────────────────────────────────────────────────
# GATEKEEPER — pre-trade verdict, personalised by the Brain
# ─────────────────────────────────────────────────────────────────────────────

def _trades_for_mode(trades: pd.DataFrame, *, mode: str) -> pd.DataFrame:
    if len(trades) == 0 or "mode" not in trades.columns:
        return trades.iloc[0:0].copy()
    mode_col = trades["mode"].astype("string").fillna("")
    return trades.loc[mode_col == mode].copy()


def _confidence_from_trade_count(n_trades: int) -> str:
    if n_trades < 30:
        return "low"
    if n_trades < 100:
        return "medium"
    return "high"


def _merge_gatekeeper_verdicts(*verdicts: str) -> str:
    if "REJECT" in verdicts:
        return "REJECT"
    if "MODIFY" in verdicts:
        return "MODIFY"
    return "APPROVE"


def _latest_trade_timestamp(trades: pd.DataFrame) -> str | None:
    if len(trades) == 0:
        return None
    for column in ("exit_time", "entry_time"):
        if column not in trades.columns:
            continue
        timestamps = pd.to_datetime(trades[column], utc=True, errors="coerce").dropna()
        if not timestamps.empty:
            latest = timestamps.max()
            return latest.isoformat() if hasattr(latest, "isoformat") else str(latest)
    return None


def _dedupe_rationale(lines: list[str]) -> list[str]:
    deduped: list[str] = []
    for line in lines:
        if line and line not in deduped:
            deduped.append(line)
    return deduped


def _evaluate_validate_rules(
    *,
    brain: FullBrain,
    direction: str,
    proposed_size_pct: float,
    asset: str,
    regime: str,
    current_drawdown: float,
    source_label: str,
) -> tuple[str, float, list[str]]:
    rationale: list[str] = []
    verdict = "APPROVE"
    recommended_size = proposed_size_pct

    if brain.edge_profile.get("available"):
        for bucket in brain.edge_profile.get("alpha_negative", []):
            if (
                bucket["asset"] == asset
                and bucket["direction"] == direction
                and bucket["regime"] == regime
                and bucket["n_trades"] >= 5
                and bucket["sharpe"] < -0.5
            ):
                verdict = "REJECT"
                rationale.append(
                    f"{source_label} shows {bucket['n_trades']} previous {direction} trades on {asset} in {regime} regime "
                    f"with Sharpe {bucket['sharpe']:.2f} and win rate {bucket['win_rate']:.1f}%. Negative-EV setup."
                )

    if brain.sizing_calibration.get("available") and verdict != "REJECT":
        calibration = brain.sizing_calibration["by_regime"].get(regime)
        if calibration and calibration["n_trades"] >= 10:
            multiplier = calibration["recommended_size_multiplier"]
            if multiplier < 0.7:
                recommended_size = proposed_size_pct * multiplier
                verdict = "MODIFY"
                rationale.append(
                    f"{source_label} shows in {regime} you oversize losers by {1/multiplier:.1f}x — "
                    f"recommended size: {recommended_size:.2f}% (was {proposed_size_pct:.2f}%)."
                )

    if brain.behavioural_signature.get("available") and verdict != "REJECT":
        dd_response = brain.behavioural_signature.get("drawdown_response", {})
        if dd_response.get("interpretation") == "escalates" and current_drawdown > 0.05:
            verdict = "MODIFY"
            recommended_size = min(recommended_size, proposed_size_pct * 0.5)
            rationale.append(
                f"You're in {current_drawdown*100:.1f}% drawdown and {source_label.lower()} shows you escalate "
                f"size during drawdowns. Halving recommended."
            )

    if brain.regime_map.get("available") and verdict != "REJECT":
        cell = brain.regime_map["cells"].get(regime)
        if cell and cell["sharpe"] < -0.3 and cell["trade_count"] >= 10:
            verdict = "REJECT"
            rationale.append(
                f"{source_label} shows Sharpe {cell['sharpe']:.2f} over {cell['trade_count']} trades in {regime} regime. "
                f"Negative expectation — skip this entry."
            )

    return verdict, recommended_size, rationale


def _record_gatekeeper_live_event(
    db: Session,
    strategy_id: int,
    *,
    kind: str,
    title: str,
    rationale: list[str],
    data: dict[str, Any],
) -> None:
    record_brain_event(
        db,
        strategy_id,
        kind=kind,
        title=title,
        body=" | ".join(rationale[:2]),
        data=data,
    )


def gatekeeper_validate_trade(
    strategy_id: int,
    *,
    direction: str,
    proposed_size_pct: float,
    asset: str,
    regime: str,
    current_drawdown: float = 0.0,
    leverage: int = 1,
    db: Session | None = None,
) -> dict[str, Any]:
    """Pre-trade verdict that consults the Brain.

    Returns one of: APPROVE / MODIFY / REJECT with personalised rationale.
    """
    trades = load_trades(strategy_id)
    snapshots = load_snapshots(strategy_id)
    brain = compute_full_brain(strategy_id, trades, snapshots)
    live_trades = _trades_for_mode(trades, mode="live")
    live_trade_count = int(len(live_trades))
    use_live_evidence = live_trade_count >= MIN_TRADES_FOR_STATS
    live_brain = compute_full_brain(strategy_id, live_trades, snapshots) if live_trade_count else None

    live_verdict = "APPROVE"
    live_recommended_size = proposed_size_pct
    live_rationale: list[str] = []
    if use_live_evidence and live_brain is not None:
        live_verdict, live_recommended_size, live_rationale = _evaluate_validate_rules(
            brain=live_brain,
            direction=direction,
            proposed_size_pct=proposed_size_pct,
            asset=asset,
            regime=regime,
            current_drawdown=current_drawdown,
            source_label="Live Brain",
        )

    fallback_verdict, fallback_recommended_size, fallback_rationale = _evaluate_validate_rules(
        brain=brain,
        direction=direction,
        proposed_size_pct=proposed_size_pct,
        asset=asset,
        regime=regime,
        current_drawdown=current_drawdown,
        source_label="Historical Brain",
    )

    verdict = _merge_gatekeeper_verdicts(live_verdict, fallback_verdict)
    recommended_size = proposed_size_pct
    if verdict == "MODIFY":
        candidates = [
            value
            for value in (live_recommended_size, fallback_recommended_size)
            if value < proposed_size_pct
        ]
        if candidates:
            recommended_size = min(candidates)

    rationale: list[str] = []
    if not use_live_evidence:
        rationale.append(
            f"Insufficient live evidence ({live_trade_count} trade{'s' if live_trade_count != 1 else ''}); "
            "falling back to historical Brain data."
        )
    rationale.extend(live_rationale)
    rationale.extend(fallback_rationale)

    if leverage * proposed_size_pct > 100:
        verdict = "REJECT"
        rationale.append(f"Leverage × size = {leverage * proposed_size_pct:.1f}% exceeds 100% equity.")

    confidence = _confidence_from_trade_count(live_trade_count) if use_live_evidence else "low"
    rationale = _dedupe_rationale(rationale)

    if verdict == "APPROVE" and not live_rationale and not fallback_rationale:
        if use_live_evidence:
            rationale.append(
                f"Live Brain found no blocking evidence for {direction} {asset} in {regime}; "
                f"approving with {confidence} confidence ({live_trade_count} live trades consulted)."
            )
        else:
            rationale.append(
                f"No prior data for {direction} {asset} in {regime} regime — approving with {confidence} confidence "
                f"(Brain has {len(trades)} trades total, {brain.maturation['stage']} stage)."
            )

    n_trades_consulted = live_trade_count if use_live_evidence else int(len(trades))
    brain_stage = (
        live_brain.maturation["stage"]
        if use_live_evidence and live_brain is not None
        else brain.maturation["stage"]
    )

    if db is not None and use_live_evidence:
        _record_gatekeeper_live_event(
            db,
            strategy_id,
            kind="gatekeeper_live_validate",
            title=f"Live gatekeeper validate: {verdict} {direction} {asset} in {regime}",
            rationale=rationale,
            data={
                "evidence_source": "live",
                "asset": asset,
                "direction": direction,
                "regime": regime,
                "verdict": verdict,
                "proposed_size_pct": proposed_size_pct,
                "recommended_size_pct": round(recommended_size, 4),
                "confidence": confidence,
                "brain_stage": brain_stage,
                "n_trades_consulted": n_trades_consulted,
            },
        )

    return {
        "verdict": verdict,
        "proposed_size_pct": proposed_size_pct,
        "recommended_size_pct": round(recommended_size, 4),
        "rationale": rationale,
        "confidence": confidence,
        "brain_stage": brain_stage,
        "n_trades_consulted": n_trades_consulted,
    }


def gatekeeper_size_position(
    strategy_id: int,
    *,
    asset: str,
    regime: str,
    base_size_pct: float,
    db: Session | None = None,
) -> dict[str, Any]:
    """Pure sizing recommendation from the Brain — no approve/reject."""
    trades = load_trades(strategy_id)
    snapshots = load_snapshots(strategy_id)
    live_trades = _trades_for_mode(trades, mode="live")
    live_trade_count = int(len(live_trades))
    use_live_evidence = live_trade_count >= MIN_TRADES_FOR_STATS
    live_brain = compute_full_brain(strategy_id, live_trades, snapshots) if live_trade_count else None

    if use_live_evidence and live_brain is not None and live_brain.sizing_calibration.get("available"):
        calibration = live_brain.sizing_calibration["by_regime"].get(regime)
        if calibration:
            multiplier = calibration["recommended_size_multiplier"]
            payload = {
                "recommended_size_pct": round(base_size_pct * multiplier, 4),
                "multiplier": multiplier,
                "confidence": _confidence_from_trade_count(live_trade_count),
                "n_trades": live_trade_count,
                "reason": f"Live Brain evidence: {calibration['interpretation']}",
            }
            if db is not None:
                _record_gatekeeper_live_event(
                    db,
                    strategy_id,
                    kind="gatekeeper_live_size",
                    title=f"Live gatekeeper sizing: {asset} in {regime}",
                    rationale=[payload["reason"]],
                    data={
                        "evidence_source": "live",
                        "asset": asset,
                        "regime": regime,
                        "base_size_pct": base_size_pct,
                        "recommended_size_pct": payload["recommended_size_pct"],
                        "multiplier": multiplier,
                        "confidence": payload["confidence"],
                        "n_trades_consulted": payload["n_trades"],
                    },
                )
            return payload

    brain = compute_full_brain(strategy_id, trades, snapshots)
    live_prefix = ""
    if not use_live_evidence:
        live_prefix = (
            f"insufficient live evidence ({live_trade_count} trade{'s' if live_trade_count != 1 else ''}); "
        )

    if not brain.sizing_calibration.get("available"):
        return {
            "recommended_size_pct": base_size_pct,
            "multiplier": 1.0,
            "confidence": "low",
            "n_trades": int(len(trades)),
            "reason": f"{live_prefix}insufficient brain data — using base size",
        }

    calibration = brain.sizing_calibration["by_regime"].get(regime)
    if not calibration:
        return {
            "recommended_size_pct": base_size_pct,
            "multiplier": 1.0,
            "confidence": "low",
            "n_trades": int(len(trades)),
            "reason": f"{live_prefix}no prior trades in {regime} regime",
        }

    multiplier = calibration["recommended_size_multiplier"]
    return {
        "recommended_size_pct": round(base_size_pct * multiplier, 4),
        "multiplier": multiplier,
        "confidence": "low",
        "n_trades": calibration["n_trades"],
        "reason": f"{live_prefix}{calibration['interpretation']}",
    }


# ─────────────────────────────────────────────────────────────────────────────
# MEMORY — process trades and update brain.json
# ─────────────────────────────────────────────────────────────────────────────

def memory_ingest_trade(strategy_id: int, trade_row: dict[str, Any]) -> dict[str, Any]:
    """Record a single trade and recompute the Brain."""
    append_trades(strategy_id, [trade_row])
    return refresh_brain(strategy_id)


def memory_ingest_live_trade(strategy_id: int, trade_row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    execution_id = str(trade_row.get("execution_id") or "")
    deployment_id = str(trade_row.get("deployment_id") or "")

    if execution_id and live_trade_exists(
        strategy_id,
        execution_id=execution_id,
        deployment_id=deployment_id,
    ):
        return get_brain_json(strategy_id), False

    append_trades(strategy_id, [trade_row])
    return refresh_brain(strategy_id), True


def ingest_live_trade_and_record_event(
    db: Session,
    strategy_id: int,
    trade_row: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    payload = dict(trade_row)
    payload["strategy_id"] = strategy_id
    payload.setdefault("mode", "live")
    structured, ingested = memory_ingest_live_trade(strategy_id, payload)

    if not ingested:
        return structured, False

    live_trades = _trades_for_mode(load_trades(strategy_id), mode="live")
    live_trade_count = int(len(live_trades))
    latest_trade_at = _latest_trade_timestamp(live_trades)
    graph_hash = str(payload.get("graph_hash") or "")

    record_brain_event(
        db,
        strategy_id,
        kind="live_trade_ingested",
        title=f"Live trade ingested: {payload.get('asset', '')} {payload.get('direction', '')}".strip(),
        body=(
            f"deployment_id={payload.get('deployment_id') or ''} "
            f"execution_id={payload.get('execution_id') or ''} "
            f"graph_hash={graph_hash}"
        ).strip(),
        data={
            "asset": payload.get("asset"),
            "direction": payload.get("direction"),
            "graph_hash": graph_hash,
            "deployment_id": payload.get("deployment_id"),
            "execution_id": payload.get("execution_id"),
            "live_trade_count": live_trade_count,
            "latest_trade_at": latest_trade_at,
            "second_trade_count": int(structured.get("maturation", {}).get("trade_count", 0) or 0),
        },
    )
    return structured, True


def memory_ingest_trades_bulk(strategy_id: int, trade_rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not trade_rows:
        return refresh_brain(strategy_id)
    append_trades(strategy_id, trade_rows)
    return refresh_brain(strategy_id)


def memory_ingest_backtest_run(
    strategy_id: int,
    *,
    graph_hash: str,
    trade_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Replace prior backtest trades with the same graph_hash by this new set.

    Use this entry point for backtest-mode ingestion (instead of
    `memory_ingest_trades_bulk`) so re-running the same backtest doesn't
    accumulate duplicate trades in trades.parquet. Live fills still
    accumulate via the bulk helper above — those are real events that
    should never be replaced.
    """
    from harness_core.brain.storage import replace_backtest_run

    if not trade_rows:
        return refresh_brain(strategy_id)
    replace_backtest_run(strategy_id, graph_hash=graph_hash, new_rows=trade_rows)
    return refresh_brain(strategy_id)


def refresh_brain(strategy_id: int) -> dict[str, Any]:
    trades = load_trades(strategy_id)
    snapshots = load_snapshots(strategy_id)
    brain = compute_full_brain(strategy_id, trades, snapshots)
    payload = brain.to_dict()
    save_brain_json(strategy_id, payload)
    return payload


def get_brain_json(strategy_id: int) -> dict[str, Any]:
    """Read brain.json without recompute (fast path)."""
    cached = load_brain_json(strategy_id)
    if cached and "maturation" in cached:
        return cached
    return refresh_brain(strategy_id)
