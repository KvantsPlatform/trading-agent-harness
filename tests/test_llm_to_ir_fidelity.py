"""Pin the LLM-to-IR fidelity fixes from the eight-finding audit.

Each test maps to one finding in the audit. The fixes live in
`app/compiler/{compiler,validator}.py` plus `app/engine/audit.py`.
Pure-Python — no nautilus_trader required (the compiler stack doesn't
import the engine).
"""
from __future__ import annotations

import pytest

from harness_core.compiler.compiler import (
    _extract_params,
    _signal_action,
    _signal_direction,
    compile_graph,
)
from harness_core.compiler.validator import ValidationError, validate_graph


def _wrap(nodes: list[dict], edges: list[dict]) -> dict:
    """Wrap nodes+edges into the canonical graph shape with schema_version."""
    return {"schema_version": "1.0.0", "nodes": nodes, "edges": edges}


def _node(nid: str, ntype: str, params: dict | None = None) -> dict:
    return {
        "id": nid,
        "type": ntype,
        "position": {"x": 0, "y": 0},
        "data": {"params": params or {}},
    }


def _edge(eid: str, src: str, src_h: str, tgt: str, tgt_h: str) -> dict:
    return {
        "id": eid,
        "source": src,
        "sourceHandle": src_h,
        "target": tgt,
        "targetHandle": tgt_h,
    }


def _minimum_valid_graph() -> dict:
    """A valid minimum graph used as the base for "tweak one thing" tests.

    price-feed → rsi → threshold-cross → entry-long → fixed-percentage
    portfolio-state → fixed-percentage
    fixed-percentage → stop-loss → market-order
    """
    return _wrap(
        nodes=[
            _node("n_pf", "price-feed", {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "binance"}),
            _node("n_rsi", "rsi", {"period": 14}),
            _node("n_thr", "threshold-cross", {"level": 30, "direction": "crosses_above"}),
            _node("n_entry", "entry-long", {}),
            _node("n_portfolio", "portfolio-state", {}),
            _node("n_size", "fixed-percentage", {"size_pct": 2, "leverage": 1}),
            _node("n_sl", "stop-loss", {"type": "fixed_pct", "distance": 3}),
            _node("n_exec", "market-order", {}),
        ],
        edges=[
            _edge("e1", "n_pf", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_thr", "value"),
            _edge("e3", "n_thr", "signal", "n_entry", "trigger"),
            _edge("e4", "n_entry", "signal", "n_size", "signal"),
            _edge("e5", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e6", "n_size", "order", "n_sl", "order"),
            _edge("e7", "n_sl", "guarded", "n_exec", "order"),
        ],
    )


# ─── Finding 1: flip-position action/direction ────────────────────────


def test_signal_action_flip_position_returns_entry() -> None:
    """The CRITICAL fix: flip-position must be tagged 'entry' or the
    runtime's `_check_entries` filters it out and zero trades are
    produced for every flip strategy."""
    assert _signal_action("flip-position") == "entry"
    assert _signal_action("entry-long") == "entry"
    assert _signal_action("entry-short") == "entry"
    assert _signal_action("exit-long") == "exit"
    assert _signal_action("exit-short") == "exit"


def test_signal_direction_flip_position_returns_flip() -> None:
    """flip-position is bidirectional — the engine resolves direction
    from triggers, not from this field. Tagging it 'long' silently
    caused the exit-signal section in _manage_position to route flip
    closures as 'long' only."""
    assert _signal_direction("flip-position") == "flip"
    assert _signal_direction("entry-long") == "long"
    assert _signal_direction("entry-short") == "short"


def test_flip_position_compiles_to_action_entry() -> None:
    """End-to-end: an LLM graph using flip-position must produce a
    signal entry with action='entry' so the runtime considers it."""
    g = _wrap(
        nodes=[
            _node("n_pf", "price-feed", {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "binance"}),
            _node("n_ema_f", "ema", {"period": 12}),
            _node("n_ema_s", "ema", {"period": 26}),
            _node("n_cu", "crossover", {"type": "cross_above"}),
            _node("n_cd", "crossover", {"type": "cross_below"}),
            _node("n_flip", "flip-position", {}),
            _node("n_portfolio", "portfolio-state", {}),
            _node("n_size", "fixed-percentage", {"size_pct": 2, "leverage": 1}),
            _node("n_sl", "stop-loss", {"type": "fixed_pct", "distance": 3}),
            _node("n_exec", "market-order", {}),
        ],
        edges=[
            _edge("e1", "n_pf", "ohlcv", "n_ema_f", "source"),
            _edge("e2", "n_pf", "ohlcv", "n_ema_s", "source"),
            _edge("e3", "n_ema_f", "ema", "n_cu", "fast"),
            _edge("e4", "n_ema_s", "ema", "n_cu", "slow"),
            _edge("e5", "n_ema_f", "ema", "n_cd", "fast"),
            _edge("e6", "n_ema_s", "ema", "n_cd", "slow"),
            _edge("e7", "n_cu", "signal", "n_flip", "long_trigger"),
            _edge("e8", "n_cd", "signal", "n_flip", "short_trigger"),
            _edge("e9", "n_flip", "signal", "n_size", "signal"),
            _edge("e10", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e11", "n_size", "order", "n_sl", "order"),
            _edge("e12", "n_sl", "guarded", "n_exec", "order"),
        ],
    )
    compiled = compile_graph(g)
    flip = next(s for s in compiled.signals if s["type"] == "flip-position")
    assert flip["action"] == "entry", \
        "flip-position must compile with action='entry' or runtime filters it out"
    assert flip["direction"] == "flip"


# ─── Finding 2: duplicate edges into same target handle ───────────────


def test_duplicate_edge_target_handle_rejected() -> None:
    """Pre-fix: two edges into the same (target, targetHandle) silently
    overwrote each other in the compiler. Now caught at validation."""
    g = _minimum_valid_graph()
    # Add a second edge into n_rsi.source (already wired from n_pf)
    g["edges"].append(_edge("e_dup", "n_pf", "ohlcv", "n_rsi", "source"))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_EDGE_TARGET"
    assert "e1" in exc.value.message or "e_dup" in exc.value.message


# ─── Finding 3: unknown node types ────────────────────────────────────


def test_unknown_node_type_rejected_with_clear_error() -> None:
    """Catalog uses 'bollinger-bands'; LLM occasionally emits the
    underscore variant 'bollinger_bands'. Pre-fix, the compiler
    silently dropped the node from the IR."""
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_bb", "bollinger_bands", {"period": 20}))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "UNKNOWN_NODE_TYPE"
    assert "bollinger_bands" in exc.value.message


def test_known_node_types_still_pass() -> None:
    """Sanity check: legitimate catalog types don't trigger the new
    rejection. Catches over-broad matching."""
    g = _minimum_valid_graph()
    validate_graph(g)  # should not raise


# ─── Finding 5: missing edge handle fields ────────────────────────────


def test_edge_missing_target_handle_rejected() -> None:
    """Pre-fix: KeyError during compile_graph → API 500. Now: clean
    INVALID_EDGE_SHAPE error so the frontend can show a useful message."""
    g = _minimum_valid_graph()
    # Strip targetHandle from one edge
    del g["edges"][0]["targetHandle"]
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "INVALID_EDGE_SHAPE"
    assert "targetHandle" in exc.value.message


def test_edge_missing_source_handle_rejected() -> None:
    g = _minimum_valid_graph()
    del g["edges"][0]["sourceHandle"]
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "INVALID_EDGE_SHAPE"


def test_edge_missing_id_accepted_with_synthetic_label() -> None:
    """`id` is OPTIONAL on edges (the canvas writes one, but historical
    fixtures and the LLM occasionally omit it). The validator uses an
    index-based synthetic label internally for error messages. Compile
    must still succeed when id is missing."""
    g = _minimum_valid_graph()
    del g["edges"][0]["id"]
    # No exception — id is optional.
    compile_graph(g)


# ─── Finding 6: multi-instance singletons ─────────────────────────────


def test_two_price_feeds_same_tuple_rejected() -> None:
    """Two price-feed nodes with identical (asset, timeframe, exchange)
    are pointless duplicates — same data, two IDs. Rejected.

    Phase 1 of the Pine importer relaxed the original blanket
    `price-feed is a singleton` rule (which rejected ALL duplicate
    feeds, even at different timeframes). Now the validator scopes
    the duplicate check to the (asset, timeframe, exchange) tuple,
    which is what truly matches "same data twice."
    """
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_pf2", "price-feed", {
        "asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "binance",
    }))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_SINGLETON_NODE"
    assert "price-feed" in exc.value.message


def test_two_price_feeds_different_tf_allowed() -> None:
    """Two feeds on the same asset at different timeframes is a
    legitimate multi-TF strategy (trend filter on a higher TF,
    entries on a lower TF). Phase 1 of the Pine importer relaxed
    the blanket singleton rule so this no longer raises."""
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_pf_hi", "price-feed", {
        "asset": "BTC/USDT:USDT", "timeframe": "4h", "exchange": "binance",
    }))
    # Must not raise.
    validate_graph(g)


def test_two_stop_losses_rejected() -> None:
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_sl2", "stop-loss", {"type": "fixed_pct", "distance": 5}))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_SINGLETON_NODE"
    assert "stop-loss" in exc.value.message


def test_two_sizing_nodes_rejected() -> None:
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_size2", "fixed-percentage", {"size_pct": 5, "leverage": 1}))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_SINGLETON_NODE"


def test_two_execution_nodes_rejected() -> None:
    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_exec2", "market-order", {}))
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_SINGLETON_NODE"


# ─── Finding 7: params at the root of a node ──────────────────────────


def test_extract_params_canonical_shape() -> None:
    """data.params is the canonical shape — must keep working."""
    node = {"id": "n1", "type": "rsi", "data": {"params": {"period": 14}}}
    assert _extract_params(node) == {"period": 14}


def test_extract_params_root_level_fallback() -> None:
    """LLM-flat shape: params at the root. Previously silently dropped;
    now read via the fallback so the user's intent reaches the engine."""
    node = {"id": "n1", "type": "rsi", "params": {"period": 14}}
    assert _extract_params(node) == {"period": 14}


def test_extract_params_canonical_wins_on_conflict() -> None:
    """When BOTH shapes are present (unusual but possible), the
    canonical data.params wins — that's what the canvas writes."""
    node = {
        "id": "n1", "type": "rsi",
        "params": {"period": 7},                   # LLM root
        "data": {"params": {"period": 14}},         # canvas canonical
    }
    assert _extract_params(node) == {"period": 14}


def test_extract_params_merge_non_overlapping_keys() -> None:
    """When both shapes carry non-overlapping keys, both are kept —
    a defensive choice so partial LLM output doesn't lose params the
    canvas had set."""
    node = {
        "id": "n1", "type": "rsi",
        "params": {"smoothing": "ema"},
        "data": {"params": {"period": 14}},
    }
    merged = _extract_params(node)
    assert merged == {"period": 14, "smoothing": "ema"}


def test_extract_params_missing_data_field() -> None:
    """No data, no params — return empty dict, not None or crash."""
    node = {"id": "n1", "type": "rsi"}
    assert _extract_params(node) == {}


# ─── Finding 8: duplicate node IDs ────────────────────────────────────


def test_duplicate_node_id_rejected() -> None:
    """Pre-fix: the {n['id'] for n in nodes} set dedupped silently.
    Now: clean DUPLICATE_NODE_ID with the offending id."""
    g = _minimum_valid_graph()
    g["nodes"].append({
        **g["nodes"][1],  # second n_rsi with same id
        "data": {"params": {"period": 21}},
    })
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "DUPLICATE_NODE_ID"
    assert "n_rsi" in exc.value.message


def test_node_missing_id_rejected() -> None:
    g = _minimum_valid_graph()
    g["nodes"].append({"type": "rsi", "data": {"params": {"period": 14}}})
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "INVALID_NODE_SHAPE"


def test_node_missing_type_rejected() -> None:
    g = _minimum_valid_graph()
    g["nodes"].append({"id": "n_oops", "data": {"params": {}}})
    with pytest.raises(ValidationError) as exc:
        validate_graph(g)
    assert exc.value.code == "INVALID_NODE_SHAPE"


# ─── Bonus: trailing-stop activation gap + max-positions findings ─────


def test_trailing_stop_only_surfaces_activation_gap_finding() -> None:
    """A trailing-stop-only graph passes the mandatory-risk-control
    check, but the user is unprotected for the first ~activation_pct
    of every trade. Audit surfaces this in findings now."""
    from harness_core.engine.audit import audit_findings_summary, audit_strategy

    g = _wrap(
        nodes=[
            _node("n_pf", "price-feed", {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "binance"}),
            _node("n_rsi", "rsi", {"period": 14}),
            _node("n_thr", "threshold-cross", {"level": 30, "direction": "crosses_above"}),
            _node("n_entry", "entry-long", {}),
            _node("n_portfolio", "portfolio-state", {}),
            _node("n_size", "fixed-percentage", {"size_pct": 2, "leverage": 1}),
            _node("n_trail", "trailing-stop", {"trail_pct": 2, "activation_pct": 1}),
            _node("n_exec", "market-order", {}),
        ],
        edges=[
            _edge("e1", "n_pf", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_thr", "value"),
            _edge("e3", "n_thr", "signal", "n_entry", "trigger"),
            _edge("e4", "n_entry", "signal", "n_size", "signal"),
            _edge("e5", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e6", "n_size", "order", "n_trail", "order"),
            _edge("e7", "n_trail", "guarded", "n_exec", "order"),
        ],
    )
    audit = audit_strategy(g)
    findings = audit_findings_summary(audit)
    kinds = {f["kind"] for f in findings}
    assert "trailing_stop_activation_gap" in kinds


def test_max_positions_with_count_above_one_surfaces_finding() -> None:
    """The engine enforces 1 position per instrument as a hard
    constraint. max-positions with max_count > 1 is misleading;
    audit surfaces it."""
    from harness_core.engine.audit import audit_findings_summary, audit_strategy

    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_mp", "max-positions", {"max_count": 3}))
    audit = audit_strategy(g)
    findings = audit_findings_summary(audit)
    kinds = {f["kind"] for f in findings}
    assert "max_positions_capped_at_one" in kinds


def test_max_positions_with_count_one_does_not_surface() -> None:
    """max-positions=1 matches the engine's hard constraint — no
    misleading config, no finding."""
    from harness_core.engine.audit import audit_findings_summary, audit_strategy

    g = _minimum_valid_graph()
    g["nodes"].append(_node("n_mp", "max-positions", {"max_count": 1}))
    audit = audit_strategy(g)
    findings = audit_findings_summary(audit)
    kinds = {f["kind"] for f in findings}
    assert "max_positions_capped_at_one" not in kinds


def test_stop_loss_plus_trailing_stop_no_activation_gap_finding() -> None:
    """With a hard stop-loss alongside trailing-stop, there's no gap —
    the hard SL covers the activation window. No finding."""
    from harness_core.engine.audit import audit_findings_summary, audit_strategy

    g = _wrap(
        nodes=[
            _node("n_pf", "price-feed", {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "binance"}),
            _node("n_rsi", "rsi", {"period": 14}),
            _node("n_thr", "threshold-cross", {"level": 30, "direction": "crosses_above"}),
            _node("n_entry", "entry-long", {}),
            _node("n_portfolio", "portfolio-state", {}),
            _node("n_size", "fixed-percentage", {"size_pct": 2, "leverage": 1}),
            _node("n_sl", "stop-loss", {"type": "fixed_pct", "distance": 3}),
            _node("n_trail", "trailing-stop", {"trail_pct": 2, "activation_pct": 1}),
            _node("n_exec", "market-order", {}),
        ],
        edges=[
            _edge("e1", "n_pf", "ohlcv", "n_rsi", "source"),
            _edge("e2", "n_rsi", "rsi", "n_thr", "value"),
            _edge("e3", "n_thr", "signal", "n_entry", "trigger"),
            _edge("e4", "n_entry", "signal", "n_size", "signal"),
            _edge("e5", "n_portfolio", "portfolio", "n_size", "portfolio"),
            _edge("e6", "n_size", "order", "n_sl", "order"),
            _edge("e7", "n_sl", "guarded", "n_trail", "order"),
            _edge("e8", "n_trail", "guarded", "n_exec", "order"),
        ],
    )
    audit = audit_strategy(g)
    findings = audit_findings_summary(audit)
    kinds = {f["kind"] for f in findings}
    assert "trailing_stop_activation_gap" not in kinds


# ─── Regression: baseline minimum graph still compiles ────────────────


def test_minimum_valid_graph_still_compiles() -> None:
    """Make sure none of the new validation rules over-reach and
    reject a clean baseline graph."""
    g = _minimum_valid_graph()
    compiled = compile_graph(g)
    assert len(compiled.price_feeds) == 1
    assert len(compiled.signals) == 1
    assert compiled.signals[0]["action"] == "entry"
