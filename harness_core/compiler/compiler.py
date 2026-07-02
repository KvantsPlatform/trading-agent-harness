from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from harness_core.compiler.validator import topological_sort, validate_graph
from harness_core.strategy_metadata import extract_graph_metadata, normalize_stock_price_feed_params


@dataclass
class CompiledStrategy:
    """Normalised intermediate representation of a graph ready for the backtest engine.

    The engine walks this at every bar. Keeping it as a plan (not codegen)
    means we can execute in pandas directly without evaluating strings.
    """

    strategy_id: str
    price_feeds: list[dict[str, Any]] = field(default_factory=list)
    funding_feeds: list[dict[str, Any]] = field(default_factory=list)
    constants: dict[str, float] = field(default_factory=dict)
    indicators: list[dict[str, Any]] = field(default_factory=list)
    conditions: list[dict[str, Any]] = field(default_factory=list)
    logic_gates: list[dict[str, Any]] = field(default_factory=list)
    signals: list[dict[str, Any]] = field(default_factory=list)
    sizing: list[dict[str, Any]] = field(default_factory=list)
    risk: list[dict[str, Any]] = field(default_factory=list)
    execution: list[dict[str, Any]] = field(default_factory=list)
    customs: list[dict[str, Any]] = field(default_factory=list)
    edges_by_target: dict[tuple[str, str], tuple[str, str]] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    asset_class: str | None = None
    venue: str | None = None
    symbols: list[str] = field(default_factory=list)
    data_source: str | None = None
    adjustment_mode: str | None = None
    extended_hours: bool = False
    stock_session: dict[str, Any] = field(default_factory=dict)
    # Set when the graph is a cross-sectional basket (World 4 / T3): routes to the
    # dedicated vectorized portfolio engine. {"universe": {...}, "params": {...}}.
    cross_sectional: dict[str, Any] | None = None
    # Set when the graph is a delta-neutral carry book (World 2 / T2, two-leg):
    # routes to the vectorized two-leg engine. {"params": {...}}.
    carry: dict[str, Any] | None = None
    # Set when the graph is a relative-value pairs trade (World 3, two-leg):
    # routes to the vectorized pairs engine. {"params": {...}}.
    pairs: dict[str, Any] | None = None
    # Set when the strategy is the FORMULA representation (PRD Req 7) — an alpha
    # expression + config envelope, NOT a node graph. Routes to the in-house
    # vectorized formula engine (app/engine/formula.py). Carries the full
    # envelope: {"expression": "<alpha>", "config": {...}}. Built via
    # CompiledStrategy.from_formula(); never produced by compile_graph().
    formula: dict[str, Any] | None = None

    @classmethod
    def from_formula(
        cls, envelope: dict[str, Any], strategy_id: str = "formula"
    ) -> "CompiledStrategy":
        """Build a CompiledStrategy that carries a formula envelope so it routes
        through run_backtest's formula branch. The envelope is the PRD Req 7
        schema: {"representation":"formula","expression":...,"config":{...}}."""
        return cls(
            strategy_id=strategy_id,
            formula={
                "expression": envelope.get("expression", ""),
                "config": envelope.get("config", {}) or {},
            },
        )

    def upstream_var(self, node_id: str, handle_id: str) -> str | None:
        src = self.edges_by_target.get((node_id, handle_id))
        if src is None:
            return None
        src_node_id, src_handle = src
        return var_name(src_node_id, src_handle)


def var_name(node_id: str, handle_id: str) -> str:
    return f"{node_id.replace('-', '_')}__{handle_id}"


def compile_graph(graph: dict[str, Any], strategy_id: str = "strategy") -> CompiledStrategy:
    validate_graph(graph)

    nodes = graph["nodes"]
    edges = graph["edges"]
    strategy_metadata = extract_graph_metadata(graph)

    edges_by_target: dict[tuple[str, str], tuple[str, str]] = {}
    for e in edges:
        edges_by_target[(e["target"], e["targetHandle"])] = (e["source"], e["sourceHandle"])

    ordered = topological_sort(nodes, edges)

    compiled = CompiledStrategy(
        strategy_id=strategy_id,
        edges_by_target=edges_by_target,
        **strategy_metadata.to_compiled_fields(),
    )
    compiled.order = [n["id"] for n in ordered]

    signal_bucket: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sizing_after: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for n in ordered:
        category = _category_of(n["type"])
        entry = {
            "id": n["id"],
            "type": n["type"],
            "params": _extract_params(n),
            "sweep_metadata": _extract_sweep_metadata(n),
        }

        if category == "data":
            if n["type"] == "price-feed":
                if compiled.asset_class == "stock":
                    entry["params"] = normalize_stock_price_feed_params(entry["params"], strategy_metadata)
                compiled.price_feeds.append(entry)
            elif n["type"] == "funding-rate-feed":
                # Emits a bar-aligned `funding` scalar (the perp funding rate) that
                # condition nodes can read — the engine loads + forward-fills the
                # real funding history at backtest time. World-2 carry.
                compiled.funding_feeds.append(entry)
            elif n["type"] == "universe":
                # World-4 cross-sectional basket: the set of assets to rank.
                compiled.cross_sectional = compiled.cross_sectional or {}
                compiled.cross_sectional["universe"] = entry["params"]
            elif n["type"] == "constant-value":
                compiled.constants[var_name(n["id"], "value")] = float(entry["params"].get("value", 0))
            elif n["type"] == "portfolio-state":
                pass
        elif category == "cross_sectional":
            # The cross-sectional strategy node (rank → long top-N / short bottom-N
            # → rebalance). Carries the portfolio params; routes to the vectorized
            # cross-sectional engine. World 4 / T3.
            compiled.cross_sectional = compiled.cross_sectional or {}
            compiled.cross_sectional["params"] = entry["params"]
        elif category == "carry":
            # Delta-neutral carry strategy node (long spot + short perp, collect
            # funding). Routes to the two-leg vectorized engine. World 2 / T2.
            compiled.carry = {"params": entry["params"]}
        elif category == "pairs":
            # Relative-value pairs strategy node (long A / short B on spread
            # mean-reversion). Routes to the pairs engine. World 3.
            compiled.pairs = {"params": entry["params"]}
        elif category == "indicator":
            entry["source_var"] = compiled.upstream_var(n["id"], "source")
            if n["type"] == "formula":
                entry["a_var"] = compiled.upstream_var(n["id"], "a")
                entry["b_var"] = compiled.upstream_var(n["id"], "b")
                entry["c_var"] = compiled.upstream_var(n["id"], "c")
                entry["d_var"] = compiled.upstream_var(n["id"], "d")
            elif n["type"] == "signal-strength":
                entry["value_var"] = compiled.upstream_var(n["id"], "value")
            compiled.indicators.append(entry)
        elif category == "condition":
            if n["type"] == "threshold-cross":
                entry["value_var"] = compiled.upstream_var(n["id"], "value")
            elif n["type"] == "crossover":
                entry["fast_var"] = compiled.upstream_var(n["id"], "fast")
                entry["slow_var"] = compiled.upstream_var(n["id"], "slow")
            elif n["type"] == "compare":
                entry["a_var"] = compiled.upstream_var(n["id"], "a")
                entry["b_var"] = compiled.upstream_var(n["id"], "b")
            elif n["type"] == "range-check":
                entry["value_var"] = compiled.upstream_var(n["id"], "value")
            elif n["type"] == "time-filter":
                pass
            elif n["type"] == "cooldown":
                entry["trigger_var"] = compiled.upstream_var(n["id"], "trigger")
            elif n["type"] == "confirmation":
                entry["signal_var"] = compiled.upstream_var(n["id"], "signal")
            elif n["type"] == "slope":
                entry["value_var"] = compiled.upstream_var(n["id"], "value")
            elif n["type"] == "consecutive-bars":
                entry["trigger_var"] = compiled.upstream_var(n["id"], "trigger")
            compiled.conditions.append(entry)
        elif category == "logic":
            if n["type"] == "not-gate":
                entry["inputs"] = {"signal": compiled.upstream_var(n["id"], "signal")}
            else:
                entry["inputs"] = {
                    handle: compiled.upstream_var(n["id"], handle) for handle in ("a", "b", "c", "d")
                }
            compiled.logic_gates.append(entry)
        elif category == "signal":
            if n["type"] == "flip-position":
                entry["long_trigger_var"] = compiled.upstream_var(n["id"], "long_trigger")
                entry["short_trigger_var"] = compiled.upstream_var(n["id"], "short_trigger")
            else:
                entry["trigger_var"] = compiled.upstream_var(n["id"], "trigger")
                entry["qty_var"] = compiled.upstream_var(n["id"], "qty")
                entry["limit_price_var"] = compiled.upstream_var(n["id"], "limit_price")
                entry["stop_price_var"] = compiled.upstream_var(n["id"], "stop_price")
            entry["direction"] = _signal_direction(n["type"])
            entry["action"] = _signal_action(n["type"])
            compiled.signals.append(entry)
        elif category == "sizing":
            entry["signal_var"] = compiled.upstream_var(n["id"], "signal")
            entry["portfolio_var"] = compiled.upstream_var(n["id"], "portfolio")
            entry["atr_var"] = compiled.upstream_var(n["id"], "atr")
            entry["volatility_var"] = compiled.upstream_var(n["id"], "volatility")
            # Optional conviction wire — when present, sizing scales by [0,1] strength.
            entry["strength_var"] = compiled.upstream_var(n["id"], "strength")
            compiled.sizing.append(entry)
        elif category == "risk":
            entry["order_var"] = compiled.upstream_var(n["id"], "order")
            entry["price_var"] = compiled.upstream_var(n["id"], "price")
            if n["type"] == "stop-loss":
                entry["stop_price_var"] = compiled.upstream_var(n["id"], "stop_price")
                entry["long_stop_price_var"] = compiled.upstream_var(n["id"], "long_stop_price")
                entry["short_stop_price_var"] = compiled.upstream_var(n["id"], "short_stop_price")
                entry["loss_ticks_var"] = compiled.upstream_var(n["id"], "loss_ticks")
                entry["long_loss_ticks_var"] = compiled.upstream_var(n["id"], "long_loss_ticks")
                entry["short_loss_ticks_var"] = compiled.upstream_var(n["id"], "short_loss_ticks")
            elif n["type"] == "take-profit":
                entry["take_profit_price_var"] = compiled.upstream_var(n["id"], "take_profit_price")
                entry["long_take_profit_price_var"] = compiled.upstream_var(n["id"], "long_take_profit_price")
                entry["short_take_profit_price_var"] = compiled.upstream_var(n["id"], "short_take_profit_price")
                entry["profit_ticks_var"] = compiled.upstream_var(n["id"], "profit_ticks")
                entry["long_profit_ticks_var"] = compiled.upstream_var(n["id"], "long_profit_ticks")
                entry["short_profit_ticks_var"] = compiled.upstream_var(n["id"], "short_profit_ticks")
            elif n["type"] == "trailing-stop":
                entry["trail_points_var"] = compiled.upstream_var(n["id"], "trail_points")
                entry["trail_offset_var"] = compiled.upstream_var(n["id"], "trail_offset")
            # llm-decision-review accepts up to 4 optional scalar context
            # inputs the user can wire from any indicator. These get fed
            # into the LLM prompt at decision time so the model can
            # reason about "RSI is 75 at entry, that's suspicious." The
            # other risk nodes ignore these fields harmlessly.
            if n["type"] == "llm-decision-review":
                entry["context_a_var"] = compiled.upstream_var(n["id"], "context_a")
                entry["context_b_var"] = compiled.upstream_var(n["id"], "context_b")
                entry["context_c_var"] = compiled.upstream_var(n["id"], "context_c")
                entry["context_d_var"] = compiled.upstream_var(n["id"], "context_d")
            compiled.risk.append(entry)
        elif category == "execution":
            entry["order_var"] = compiled.upstream_var(n["id"], "order")
            compiled.execution.append(entry)
        elif category == "custom":
            # Pine-custom emission accepts both canvas shapes:
            #   * data.params.<key>   — canonical (matches every other node)
            #   * data.<key>          — what the plan's Task 14.1 snippet
            #                            shows and what import-time emitters
            #                            may produce
            # Read from data.params first (wins on tie), then fall back to
            # the flat data.<key>. node_id is surfaced alongside the legacy
            # id key so callers using either field keep working.
            data = n.get("data") or {}
            nested = data.get("params") if isinstance(data.get("params"), dict) else {}
            def _custom_pick(key: str, default):
                if key in nested:
                    return nested[key]
                if key in data:
                    return data[key]
                return default
            signature = _custom_pick("signature", {}) or {}
            entry.update({
                "node_id": n["id"],
                "pine_snippet": _custom_pick("pine_snippet", ""),
                "signature": signature,
                "input_vars": {
                    p["name"]: compiled.upstream_var(n["id"], p["name"])
                    for p in signature.get("inputs", [])
                    if isinstance(p, dict) and isinstance(p.get("name"), str)
                },
                "exec_mode": _custom_pick("exec_mode", "interpreter"),
                "exec_meta": _custom_pick("exec_meta", {}),
                "import_reason": _custom_pick("import_reason", ""),
            })
            # `params` sub-dict (Pine `input.int(...)` knobs etc.) only
            # lives under data.params.params per the canonical shape; we
            # rewrap and pass through _extract_params to unwrap any
            # {value, min, max, step, label} sweep-metadata dicts.
            nested_params = nested.get("params") if isinstance(nested.get("params"), dict) else None
            if nested_params is None and isinstance(data.get("params"), dict) and "params" not in nested:
                # `data.params` itself IS the params dict (plan-test shape).
                # If nested already had params/signature/etc it'd have been
                # caught above; in the flat shape data.params == {} so we
                # skip. The flat shape's tunable knobs live in data.params
                # as a sibling of pine_snippet — covered by entry["params"]
                # which was already filled by _extract_params(n) at top.
                pass
            if isinstance(nested_params, dict):
                nested_node = {"data": {"params": nested_params}}
                entry["params"] = _extract_params(nested_node)
                entry["sweep_metadata"] = _extract_sweep_metadata(nested_node)
            compiled.customs.append(entry)

    return compiled


def _category_of(node_type: str) -> str:
    mapping = {
        "price-feed": "data",
        "funding-rate-feed": "data",
        "universe": "data",
        "cross-sectional-momentum": "cross_sectional",
        "delta-neutral-carry": "carry",
        "pairs-trade": "pairs",
        "constant-value": "data",
        "portfolio-state": "data",
        "sma": "indicator",
        "ema": "indicator",
        "rsi": "indicator",
        "bollinger-bands": "indicator",
        "atr": "indicator",
        "macd": "indicator",
        "stochastic": "indicator",
        "adx": "indicator",
        "vwap": "indicator",
        "obv": "indicator",
        "volume-sma": "indicator",
        "realised-volatility": "indicator",
        "supertrend": "indicator",
        "formula": "indicator",
        "signal-strength": "indicator",
        "rma": "indicator",
        "wma": "indicator",
        "vwma": "indicator",
        "hma": "indicator",
        "dema": "indicator",
        "tema": "indicator",
        "cci": "indicator",
        "mfi": "indicator",
        "williams-r": "indicator",
        "roc": "indicator",
        "momentum": "indicator",
        "keltner-channel": "indicator",
        "donchian-channel": "indicator",
        "highest-lowest": "indicator",
        "linear-regression": "indicator",
        "standard-deviation": "indicator",
        "threshold-cross": "condition",
        "crossover": "condition",
        "compare": "condition",
        "range-check": "condition",
        "time-filter": "condition",
        "cooldown": "condition",
        "confirmation": "condition",
        "consecutive-bars": "condition",
        "slope": "condition",
        "and-gate": "logic",
        "or-gate": "logic",
        "not-gate": "logic",
        "majority": "logic",
        "entry-long": "signal",
        "entry-short": "signal",
        "exit-long": "signal",
        "exit-short": "signal",
        "flip-position": "signal",
        "fixed-percentage": "sizing",
        "atr-based-sizing": "sizing",
        "volatility-target": "sizing",
        "fixed-amount": "sizing",
        "time-exit": "risk",
        "stop-loss": "risk",
        "take-profit": "risk",
        "trailing-stop": "risk",
        "max-drawdown-limit": "risk",
        "max-positions": "risk",
        "max-exposure": "risk",
        # LLM-driven sanity check / final-decision review. Sits in the
        # risk chain so the IR can carry its config alongside SL/TP. The
        # engine fires it inside _check_entries after sizing + SL/TP are
        # computed, before submit_order — the LLM gets to inspect the
        # FULL configured order and either approve, modify, or block.
        "llm-decision-review": "risk",
        "market-order": "execution",
        "limit-order": "execution",
        "pine-custom": "custom",
    }
    return mapping.get(node_type, "unknown")


def _signal_direction(node_type: str) -> str:
    """Direction tag the engine uses to route signals.

    flip-position is bidirectional — the engine resolves the per-bar
    direction from long_trigger_var vs short_trigger_var, NOT from this
    field. We tag it "flip" so any code that branches on direction can
    detect "this signal has its own direction logic" rather than
    silently routing as "long" via the .get() fallback default that the
    old behaviour produced.
    """
    return {
        "entry-long": "long",
        "exit-long": "long",
        "entry-short": "short",
        "exit-short": "short",
        "flip-position": "flip",
    }.get(node_type, "long")


def _signal_action(node_type: str) -> str:
    """entry vs exit routing tag.

    flip-position opens NEW positions when the trigger fires, just like
    entry-long / entry-short. The earlier `startswith("entry")` heuristic
    sent flip-position to action="exit", which made `_check_entries`
    filter it out and the dedicated flip handler inside `_check_entries`
    became dead code. That bug silently broke every flip-position
    strategy template / LLM output. Now it's an explicit map.
    """
    if node_type in {"entry-long", "entry-short", "flip-position"}:
        return "entry"
    return "exit"


def _extract_params(n: dict[str, Any]) -> dict[str, Any]:
    """Pull params from a node, accepting all shapes the LLM commonly emits.

    Canonical (React-Flow style, what the UI saves and the validator/audit
    expect):    {"data": {"params": {...}}}

    LLM-flat (what models occasionally produce, especially after
    summarising an existing graph): {"params": {...}}

    Sweep-metadata shape (what the Pine importer emits when a Pine input
    has discoverable bounds): each value is itself a dict like
        {"value": 14, "min": 2, "max": 100, "step": 2, "label": "RSI Length"}
    The runtime value is the `value` key; the rest is metadata the sweep
    runner picks up. `_extract_sweep_metadata` reads the same source.

    Previously only the canonical scalar shape was read — flat-shape
    params were silently dropped and the engine ran on catalog defaults.
    Now we try both, with `data.params` winning on ties, and unwrap any
    {value: X, ...} dicts to expose X as the runtime scalar. The audit's
    ignored-params check uses the same path so any drift surfaces there too.
    """
    data_params = (n.get("data") or {}).get("params") or {}
    root_params = n.get("params") if isinstance(n.get("params"), dict) else {}
    # data.params wins on tie — that's the canonical shape and what the
    # canvas writes. Root-level params are a recovery path for LLM output.
    merged = {**root_params, **data_params}
    out: dict[str, Any] = {}
    for k, v in merged.items():
        if isinstance(v, dict) and "value" in v:
            out[k] = v["value"]
        else:
            out[k] = v
    return out


def _extract_sweep_metadata(n: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Pull sweep-runner metadata from a node's params, ignoring scalars.

    Parallel to `_extract_params`: walks the same `data.params` / `params`
    fallback, but instead of unwrapping `{value: X, ...}` dicts into X, it
    keeps the rest of the keys (min, max, step, label) as a sibling dict
    the sweep runner can use to enumerate parameter values.

    Scalar-shaped params (legacy and the common case) produce no entry.
    Dict-shaped params that only declare `value` (no bounds) also produce
    no entry — there's nothing to sweep.
    """
    data_params = (n.get("data") or {}).get("params") or {}
    root_params = n.get("params") if isinstance(n.get("params"), dict) else {}
    merged = {**root_params, **data_params}
    out: dict[str, dict[str, Any]] = {}
    for k, v in merged.items():
        if isinstance(v, dict) and "value" in v:
            meta = {mk: v[mk] for mk in ("min", "max", "step", "label") if mk in v}
            if meta:
                out[k] = meta
    return out
