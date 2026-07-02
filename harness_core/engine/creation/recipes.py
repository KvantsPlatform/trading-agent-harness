from __future__ import annotations

from typing import Any


def _node(node_id: str, node_type: str, x: int, y: int, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": node_id,
        "type": node_type,
        "position": {"x": x, "y": y},
        "data": {"params": params or {}},
    }


def _edge(source: str, source_handle: str, target: str, target_handle: str) -> dict[str, str]:
    return {
        "id": f"e_{source}_{source_handle}_{target}_{target_handle}",
        "source": source,
        "sourceHandle": source_handle,
        "target": target,
        "targetHandle": target_handle,
    }


def _base_nodes(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        _node("pf", "price-feed", 0, 0, {
            "asset": recipe.get("asset", "BTC/USDT:USDT"),
            "timeframe": recipe.get("timeframe", "1h"),
            "exchange": recipe.get("exchange", "okx"),
        }),
        _node("ps", "portfolio-state", 660, 160, {}),
    ]


def _entry_type(recipe: dict[str, Any]) -> str:
    side = str(recipe.get("side", "long"))
    if side not in {"long", "short"}:
        raise ValueError("side must be 'long' or 'short'")
    return f"entry-{side}"


def _market_chain(
    *,
    signal_node_id: str,
    recipe: dict[str, Any],
    include_take_profit: bool,
    include_trailing_stop: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    nodes = [
        _node("size", "fixed-percentage", 880, 80, {
            "size_pct": float(recipe.get("size_pct", 5)),
            "leverage": float(recipe.get("leverage", 1)),
        }),
        _node("sl", "stop-loss", 1100, 80, {
            "type": "fixed_pct",
            "distance": float(recipe.get("stop_loss_pct", 3)),
        }),
    ]
    edges = [
        _edge(signal_node_id, "signal", "size", "signal"),
        _edge("ps", "portfolio", "size", "portfolio"),
        _edge("size", "order", "sl", "order"),
        _edge("pf", "ohlcv", "sl", "price"),
    ]

    previous = "sl"
    if include_take_profit:
        nodes.append(_node("tp", "take-profit", 1320, 80, {
            "type": "fixed_pct",
            "distance": float(recipe.get("take_profit_pct", 6)),
        }))
        edges.extend([
            _edge(previous, "guarded", "tp", "order"),
            _edge("pf", "ohlcv", "tp", "price"),
        ])
        previous = "tp"

    if include_trailing_stop:
        nodes.append(_node("trail", "trailing-stop", 1320, 80, {
            "trail_pct": float(recipe.get("trailing_stop_pct", 2)),
            "activation_pct": float(recipe.get("trailing_activation_pct", 1)),
        }))
        edges.extend([
            _edge(previous, "guarded", "trail", "order"),
            _edge("pf", "ohlcv", "trail", "price"),
        ])
        previous = "trail"

    nodes.append(_node("mo", "market-order", 1540, 80, {
        "slippage_bps": float(recipe.get("slippage_bps", 5)),
    }))
    edges.append(_edge(previous, "guarded", "mo", "order"))
    return nodes, edges


def _mean_reversion(recipe: dict[str, Any]) -> dict[str, Any]:
    direction = str(recipe.get("direction", "crosses_below"))
    if recipe.get("side") == "short" and "direction" not in recipe:
        direction = "crosses_above"
    entry_level = float(recipe.get("entry_level", 30 if direction == "crosses_below" else 70))
    nodes = _base_nodes(recipe) + [
        _node("rsi", "rsi", 220, 0, {
            "period": int(recipe.get("rsi_period", 14)),
            "source_field": "close",
        }),
        _node("entry_cross", "threshold-cross", 440, 0, {
            "level": entry_level,
            "direction": direction,
        }),
        _node("entry", _entry_type(recipe), 660, 0, {}),
    ]
    edges = [
        _edge("pf", "ohlcv", "rsi", "source"),
        _edge("rsi", "rsi", "entry_cross", "value"),
        _edge("entry_cross", "signal", "entry", "trigger"),
    ]
    chain_nodes, chain_edges = _market_chain(
        signal_node_id="entry",
        recipe=recipe,
        include_take_profit=True,
        include_trailing_stop=False,
    )
    return {"schema_version": "1.0.0", "nodes": nodes + chain_nodes, "edges": edges + chain_edges}


def _trend_following(recipe: dict[str, Any]) -> dict[str, Any]:
    fast = int(recipe.get("fast_period", 12))
    slow = int(recipe.get("slow_period", 48))
    if fast == slow:
        raise ValueError("fast_period and slow_period must differ")
    cross_type = str(recipe.get("cross_type", "cross_above" if fast < slow else "cross_below"))
    nodes = _base_nodes(recipe) + [
        _node("ema_fast", "ema", 220, -80, {"period": fast, "source_field": "close"}),
        _node("ema_slow", "ema", 220, 80, {"period": slow, "source_field": "close"}),
        _node("entry_cross", "crossover", 440, 0, {"type": cross_type}),
        _node("entry", _entry_type(recipe), 660, 0, {}),
    ]
    edges = [
        _edge("pf", "ohlcv", "ema_fast", "source"),
        _edge("pf", "ohlcv", "ema_slow", "source"),
        _edge("ema_fast", "ema", "entry_cross", "fast"),
        _edge("ema_slow", "ema", "entry_cross", "slow"),
        _edge("entry_cross", "signal", "entry", "trigger"),
    ]
    chain_nodes, chain_edges = _market_chain(
        signal_node_id="entry",
        recipe=recipe,
        include_take_profit=False,
        include_trailing_stop=True,
    )
    return {"schema_version": "1.0.0", "nodes": nodes + chain_nodes, "edges": edges + chain_edges}


def _volatility_breakout(recipe: dict[str, Any]) -> dict[str, Any]:
    nodes = _base_nodes(recipe) + [
        _node("bb", "bollinger-bands", 220, 0, {
            "period": int(recipe.get("bb_period", 20)),
            "std_dev": float(recipe.get("bb_std_dev", 2.0)),
        }),
        _node("width_check", "range-check", 440, 0, {
            "min_value": float(recipe.get("width_min", 0.01)),
            "max_value": float(recipe.get("width_max", 999.0)),
        }),
        _node("confirm", "confirmation", 550, 0, {"bars": int(recipe.get("confirmation_bars", 2))}),
        _node("entry", _entry_type(recipe), 660, 0, {}),
    ]
    edges = [
        _edge("pf", "ohlcv", "bb", "source"),
        _edge("bb", "width", "width_check", "value"),
        _edge("width_check", "in_range", "confirm", "signal"),
        _edge("confirm", "confirmed", "entry", "trigger"),
    ]
    chain_nodes, chain_edges = _market_chain(
        signal_node_id="entry",
        recipe=recipe,
        include_take_profit=True,
        include_trailing_stop=True,
    )
    return {"schema_version": "1.0.0", "nodes": nodes + chain_nodes, "edges": edges + chain_edges}


def compile_recipe(recipe: dict[str, Any]) -> dict[str, Any]:
    """Compile a compact strategy recipe into graph JSON."""
    family = str(recipe.get("family", "mean_reversion"))
    if family == "mean_reversion":
        return _mean_reversion(recipe)
    if family == "trend_following":
        return _trend_following(recipe)
    if family == "volatility_breakout":
        return _volatility_breakout(recipe)
    raise ValueError(f"unsupported recipe family: {family}")

