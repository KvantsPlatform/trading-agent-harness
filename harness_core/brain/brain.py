from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from harness_core.models import BrainEvent, Strategy

BRAIN_TEMPLATE = """# {name} — Strategy Brain

> Persistent self-evolving memory for this strategy. The AI agent reads this file before
> every decision and appends new insights after each iteration. Treat it as the strategy's
> consciousness: identity, hypothesis, observations, learned regularities, current beliefs.

---

## Identity

- **Asset / venue:** {asset} on {exchange} · {timeframe}
- **Created:** {created_at}
- **Brain version:** {brain_version}
- **Last updated:** {updated_at}

## Hypothesis

_What edge does this strategy try to capture?_

(empty — fill in via the AI Chat: "What's the hypothesis behind this strategy?")

## Style

_How this strategy expresses its hypothesis: indicators, signals, sizing, risk._

- {indicator_summary}
- {signal_summary}
- {sizing_summary}
- {risk_summary}

## Learned Regularities

_Things the strategy has discovered after observing real market behaviour. Updated by the conscious loop._

(none yet — run a Conscious Cycle to begin learning)

## Current Beliefs

_The strategy's working theory about the market. Updated when evidence shifts._

(none yet)

## Open Questions

_Hypotheses the strategy wants to test next. The optimizer prioritises these._

- [ ] Does the EMA fast/slow ratio matter more than the absolute periods?
- [ ] Is the win rate higher in trending regimes vs ranging?
- [ ] Does adding a volume filter change the alpha?

## Decision Log

_Every conscious cycle appends one entry: what was tried, what was observed, what was learned._

(no entries yet)

---
"""


@dataclass
class BrainCycleResult:
    iteration: int
    inputs: dict[str, Any]
    insights: list[str]
    new_beliefs: list[str]
    new_questions: list[str]
    proposed_changes: list[dict[str, Any]]
    chosen_change: dict[str, Any] | None
    metrics_before: dict[str, Any]
    metrics_after: dict[str, Any] | None
    improved: bool


def get_or_seed_brain(db: Session, strategy_id: int) -> str:
    s = db.get(Strategy, strategy_id)
    if s is None:
        raise ValueError(f"Strategy {strategy_id} not found")
    if s.brain_md and s.brain_md.strip():
        return s.brain_md
    text = _seed_brain_for(s)
    s.brain_md = text
    s.brain_version = 1
    db.commit()
    db.refresh(s)
    return text


def _seed_brain_for(s: Strategy) -> str:
    graph = s.graph()
    nodes = graph.get("nodes", [])
    feed = next((n for n in nodes if n.get("type") == "price-feed"), None)
    asset = (feed or {}).get("data", {}).get("params", {}).get("asset", "—")
    timeframe = (feed or {}).get("data", {}).get("params", {}).get("timeframe", "—")
    exchange = (feed or {}).get("data", {}).get("params", {}).get("exchange", "—")

    indicator_types = [n["type"] for n in nodes if n["type"] in {
        "sma", "ema", "rsi", "macd", "bollinger-bands", "atr", "stochastic", "adx",
        "vwap", "obv", "volume-sma", "realised-volatility", "supertrend", "formula"
    }]
    signal_types = [n["type"] for n in nodes if n["type"].startswith(("entry-", "exit-", "flip-"))]
    sizing_types = [n["type"] for n in nodes if n["type"] in {
        "fixed-percentage", "atr-based-sizing", "volatility-target", "fixed-amount"
    }]
    risk_types = [n["type"] for n in nodes if n["type"] in {
        "stop-loss", "take-profit", "trailing-stop", "max-drawdown-limit",
        "max-positions", "max-exposure"
    }]

    return BRAIN_TEMPLATE.format(
        name=s.name,
        asset=asset,
        exchange=exchange,
        timeframe=timeframe,
        created_at=s.created_at.isoformat() if s.created_at else "—",
        updated_at=s.updated_at.isoformat() if s.updated_at else "—",
        brain_version=1,
        indicator_summary="Indicators: " + (", ".join(indicator_types) or "(none)"),
        signal_summary="Signals: " + (", ".join(signal_types) or "(none)"),
        sizing_summary="Sizing: " + (", ".join(sizing_types) or "(none)"),
        risk_summary="Risk: " + (", ".join(risk_types) or "(none)"),
    )


def append_brain_section(db: Session, strategy_id: int, *, heading: str, body: str) -> str:
    """Append a new dated entry under the Decision Log."""
    s = db.get(Strategy, strategy_id)
    if s is None:
        raise ValueError(f"Strategy {strategy_id} not found")
    if not s.brain_md:
        s.brain_md = _seed_brain_for(s)

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    entry = f"\n### {ts} — {heading}\n\n{body.strip()}\n"
    if "## Decision Log" in s.brain_md:
        parts = s.brain_md.rsplit("## Decision Log", 1)
        head = parts[0]
        tail = parts[1]
        if tail.strip().startswith("_"):
            tail_lines = tail.split("\n")
            kept_intro = []
            for line in tail_lines:
                kept_intro.append(line)
                if line.strip().startswith("_"):
                    break
            new_tail = "\n".join(kept_intro) + entry + "\n".join(tail_lines[len(kept_intro):])
            s.brain_md = head + "## Decision Log" + new_tail
        else:
            s.brain_md = head + "## Decision Log" + tail + entry
    else:
        s.brain_md = s.brain_md.rstrip() + "\n\n## Decision Log\n" + entry
    s.brain_version = (s.brain_version or 0) + 1
    db.commit()
    db.refresh(s)
    return s.brain_md


def overwrite_brain(db: Session, strategy_id: int, new_text: str) -> str:
    s = db.get(Strategy, strategy_id)
    if s is None:
        raise ValueError(f"Strategy {strategy_id} not found")
    s.brain_md = new_text
    s.brain_version = (s.brain_version or 0) + 1
    db.commit()
    db.refresh(s)
    return s.brain_md


def record_brain_event(
    db: Session,
    strategy_id: int,
    *,
    kind: str,
    title: str,
    body: str = "",
    data: dict[str, Any] | None = None,
) -> BrainEvent:
    ev = BrainEvent(
        strategy_id=strategy_id,
        kind=kind,
        title=title,
        body=body,
        data_json=json.dumps(data or {}),
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def list_brain_events(db: Session, strategy_id: int, limit: int = 200) -> list[dict[str, Any]]:
    rows = (
        db.query(BrainEvent)
        .filter(BrainEvent.strategy_id == strategy_id)
        .order_by(BrainEvent.timestamp.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": e.id,
            "timestamp": e.timestamp.isoformat() if e.timestamp else "",
            "kind": e.kind,
            "title": e.title,
            "body": e.body,
            "data": e.data(),
        }
        for e in rows
    ]
