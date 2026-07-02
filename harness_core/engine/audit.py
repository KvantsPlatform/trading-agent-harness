"""Strategy audit: verify a graph's params and wiring will actually be used
by the backtest engine.

User concern: "is the backtest using real data? are the indicators with my
configured periods actually being computed? are nodes with values actually
being used?"

This module produces a structured audit answering all three for any saved
strategy. Frontend can render it; the admin endpoint exposes it raw for
debugging.

Audit dimensions:

  * **data_audit** — what the engine WILL fetch (asset/timeframe/exchange),
    whether real data is reachable for that combination, and what the
    fallback chain looks like.

  * **param_audit** — for every node, the params on the canvas vs what the
    engine will actually use. Catches the case where a graph contains a
    param key the engine doesn't read.

  * **wiring_audit** — every node's incoming/outgoing edges, plus a flag
    for whether it's reachable from a price-feed AND on the path to an
    execution node. A node that's "orphaned" (e.g. an indicator wired
    nowhere downstream) is computed but its value never affects trading.

  * **summary** — terse rollup so the UI/agent can render a quick yes/no.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

# Param keys the engine reads, per node type. Source of truth: the live
# shared/node-catalog.json. The catalog defines the contract for a node's
# params; the engine reads exactly that set.
#
# Earlier this was hand-maintained and drifted (e.g. trailing-stop had
# `distance` instead of `trail_pct`, producing a false-positive audit
# report on a perfectly-fine strategy). Deriving from the catalog at
# module load means any rename / new param is picked up automatically.
def _load_engine_used_params() -> dict[str, set[str]]:
    import json
    from harness_core.config import SHARED_DIR
    out: dict[str, set[str]] = {}
    catalog_path = SHARED_DIR / "node-catalog.json"
    try:
        catalog = json.loads(catalog_path.read_text())
    except Exception:
        # If the catalog is unreachable for any reason, return an empty
        # table — the audit then can't flag ignored params, but it also
        # won't produce false positives. Better than crashing.
        return {}
    for node_spec in catalog.get("nodes", []):
        ntype = node_spec.get("type")
        if not isinstance(ntype, str):
            continue
        params = node_spec.get("params") or {}
        out[ntype] = set(params.keys()) if isinstance(params, dict) else set()
    return out


ENGINE_USED_PARAMS: dict[str, set[str]] = _load_engine_used_params()

# Exchange → which TFs it serves natively. Pulled from
# data_service/ccxt_fetcher.NATIVE_TIMEFRAMES; keep in sync.
_NATIVE_TIMEFRAMES_FALLBACK = {"1m", "5m", "15m", "1h", "4h", "1d"}


def _audit_data(price_feed_params: dict[str, Any]) -> dict[str, Any]:
    """What the engine will fetch and from where."""
    from harness_core.data_service.ccxt_fetcher import (
        NATIVE_TIMEFRAMES,
        TIMEFRAME_MS,
        is_native_timeframe,
        base_timeframe_for,
    )
    asset = price_feed_params.get("asset", "BTC/USDT:USDT")
    timeframe = price_feed_params.get("timeframe", "1h")
    exchange = (price_feed_params.get("exchange", "bybit") or "bybit").lower()
    natives = NATIVE_TIMEFRAMES.get(exchange, _NATIVE_TIMEFRAMES_FALLBACK)
    is_native = is_native_timeframe(exchange, timeframe)
    fallback_chain = [exchange]
    if exchange != "okx":
        fallback_chain.append("okx")
    notes: list[str] = []
    if not is_native:
        base = base_timeframe_for(exchange, timeframe)
        notes.append(
            f"{timeframe} is not native to {exchange}; engine will fetch "
            f"{base} and resample locally."
        )
    if exchange in {"binance", "bybit"}:
        notes.append(
            f"{exchange} is geo-blocked from Render's US datacenter — engine "
            f"will silently fall back to OKX. Check the metrics.data_source "
            f"field on a backtest result to confirm which one served."
        )
    return {
        "asset": asset,
        "timeframe": timeframe,
        "exchange": exchange,
        "is_native_timeframe": is_native,
        "fallback_chain": fallback_chain,
        "tf_known_to_engine": timeframe in TIMEFRAME_MS,
        "native_tfs_for_exchange": sorted(natives, key=lambda t: TIMEFRAME_MS.get(t, 0)),
        "notes": notes,
    }


def _audit_params(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per-node param audit: what's set on the canvas vs what the engine reads."""
    out: list[dict[str, Any]] = []
    for n in nodes:
        nid = n.get("id", "?")
        ntype = n.get("type", "?")
        configured: dict[str, Any] = (n.get("data") or {}).get("params") or {}
        used_keys = ENGINE_USED_PARAMS.get(ntype)
        if used_keys is None:
            out.append({
                "node_id": nid,
                "type": ntype,
                "status": "unknown_node_type",
                "configured": configured,
                "ignored_keys": list(configured.keys()),
                "missing_keys": [],
            })
            continue
        configured_keys = set(configured.keys())
        ignored = sorted(configured_keys - used_keys)  # canvas had it, engine ignores
        missing = sorted(used_keys - configured_keys)  # engine reads, canvas didn't set (defaults apply)
        status = "ok" if not ignored else "has_ignored_params"
        out.append({
            "node_id": nid,
            "type": ntype,
            "status": status,
            "configured": configured,
            "engine_reads": sorted(used_keys),
            "ignored_keys": ignored,
            "missing_keys": missing,
        })
    return out


def _audit_wiring(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> dict[str, Any]:
    """Detect orphan and unreachable nodes.

    An orphan: a non-data node whose output is never consumed (no outgoing edges).
    Unreachable: a non-data, non-portfolio-state node that has no path back to
    a price-feed via incoming edges. Such a node would never see live data.
    """
    edges = [e for e in edges if isinstance(e, dict) and e.get("source") and e.get("target")]
    incoming: dict[str, list[str]] = defaultdict(list)
    outgoing: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        outgoing[e["source"]].append(e["target"])
        incoming[e["target"]].append(e["source"])

    nodes_by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and n.get("id")}

    # Reachability from price-feed: BFS over outgoing edges starting at price-feed nodes.
    price_feeds = [nid for nid, n in nodes_by_id.items() if n.get("type") == "price-feed"]
    reachable_from_feed: set[str] = set()
    queue = list(price_feeds)
    while queue:
        nid = queue.pop()
        if nid in reachable_from_feed:
            continue
        reachable_from_feed.add(nid)
        for child in outgoing.get(nid, []):
            queue.append(child)

    # Reachability TO an execution node: reverse BFS from execution nodes.
    execution_nodes = [
        nid for nid, n in nodes_by_id.items()
        if n.get("type") in {"market-order", "limit-order"}
    ]
    feeds_into_execution: set[str] = set()
    queue = list(execution_nodes)
    while queue:
        nid = queue.pop()
        if nid in feeds_into_execution:
            continue
        feeds_into_execution.add(nid)
        for parent in incoming.get(nid, []):
            queue.append(parent)

    orphan_nodes: list[str] = []          # output never consumed
    unreachable_nodes: list[str] = []     # never sees price-feed data
    not_in_signal_path: list[str] = []    # not on the path to execution

    skip_check_types = {"price-feed", "portfolio-state", "constant-value", "market-order", "limit-order"}
    for nid, n in nodes_by_id.items():
        ntype = n.get("type")
        if ntype in skip_check_types:
            continue
        if not outgoing.get(nid):
            orphan_nodes.append(nid)
        if nid not in reachable_from_feed and ntype != "constant-value":
            unreachable_nodes.append(nid)
        if nid not in feeds_into_execution:
            not_in_signal_path.append(nid)

    return {
        "node_count": len(nodes_by_id),
        "edge_count": len(edges),
        "price_feed_ids": price_feeds,
        "execution_node_ids": execution_nodes,
        "orphan_node_ids": sorted(orphan_nodes),
        "unreachable_from_feed_ids": sorted(unreachable_nodes),
        "not_on_signal_path_ids": sorted(not_in_signal_path),
        "incoming_edges": {nid: sorted(parents) for nid, parents in incoming.items()},
        "outgoing_edges": {nid: sorted(children) for nid, children in outgoing.items()},
    }


def audit_findings_summary(
    audit: dict[str, Any],
    *,
    telemetry: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Extract the actionable issues from an audit result for the LLM.

    Reported bug: user pointed the agent at an audit issue ("dd_limit is
    unreachable from the price-feed"), the agent emitted a new graph, but
    the issue persisted. Root cause: the agent never sees the audit, only
    the raw graph. It can in theory derive reachability, but in practice
    misses the small node it was supposed to fix.

    This function returns a compact, structured list of fixable issues
    that we feed into the chat / agentic prompt every turn. Each entry has:
      - kind: a short tag the LLM can recognise (e.g. "unreachable", "orphan")
      - node_ids: which specific nodes are flagged
      - hint: a one-line repair suggestion the agent can act on

    Empty list = clean strategy; nothing to inject into the prompt.
    """
    findings: list[dict[str, Any]] = []
    wiring = audit.get("wiring") or {}
    params = audit.get("params") or []
    data = audit.get("data") or {}

    unreachable = wiring.get("unreachable_from_feed_ids") or []
    if unreachable:
        findings.append({
            "kind": "unreachable",
            "node_ids": list(unreachable),
            "hint": (
                "These nodes have no incoming edge from a price-feed-rooted "
                "subgraph, so they never see live data. Either wire them to "
                "an upstream node that reaches a price-feed, or delete them."
            ),
        })

    orphans = wiring.get("orphan_node_ids") or []
    if orphans:
        findings.append({
            "kind": "orphan",
            "node_ids": list(orphans),
            "hint": (
                "These nodes have no outgoing edge — their output is never "
                "consumed. Either wire them into the downstream signal/risk "
                "path, or delete them."
            ),
        })

    not_signal = wiring.get("not_on_signal_path_ids") or []
    if not_signal:
        findings.append({
            "kind": "not_on_signal_path",
            "node_ids": list(not_signal),
            "hint": (
                "These nodes don't reach an execution node, so even if they "
                "compute a value it never affects trading. Connect them to "
                "the entry/exit/sizing/execution chain, or delete them."
            ),
        })

    ignored_params = [
        {"node_id": p["node_id"], "node_type": p.get("node_type"), "ignored_keys": list(p["ignored_keys"])}
        for p in params
        if p.get("ignored_keys")
    ]
    if ignored_params:
        findings.append({
            "kind": "ignored_params",
            "details": ignored_params,
            "hint": (
                "These param keys are present in the node's data but the "
                "engine doesn't read them — they're typos or stale fields. "
                "Either rename to the catalog key, or remove."
            ),
        })

    if "error" in data:
        findings.append({
            "kind": "data_path",
            "node_ids": [],
            "hint": data["error"],
        })

    # ── Risk-rule semantic findings (additions from the LLM-to-IR audit) ──
    # These don't fail the build, but the LLM should know about them so
    # future graph edits adjust correctly. Each finding is actionable.
    raw_nodes = audit.get("nodes_for_findings") or []
    if raw_nodes:
        trailing_only_ids: list[str] = []
        max_positions_ids: list[tuple[str, int]] = []
        has_stop_loss = any(n.get("type") == "stop-loss" for n in raw_nodes)
        for n in raw_nodes:
            ntype = n.get("type")
            if ntype == "trailing-stop" and not has_stop_loss:
                trailing_only_ids.append(n.get("id"))
            elif ntype == "max-positions":
                count = int(((n.get("data") or {}).get("params") or {}).get("max_count", 1))
                if count > 1:
                    max_positions_ids.append((n.get("id"), count))

        if trailing_only_ids:
            findings.append({
                "kind": "trailing_stop_activation_gap",
                "node_ids": [nid for nid in trailing_only_ids if nid],
                "hint": (
                    "trailing-stop is the ONLY risk-control node, but trailing "
                    "stops have an `activation_pct` (default 1%) — until price "
                    "moves favourably by that, NO stop is active. Add a hard "
                    "stop-loss node (e.g. fixed_pct distance=3) as a backstop, "
                    "or document that the first ~1% of every trade is "
                    "unprotected."
                ),
            })

        if max_positions_ids:
            findings.append({
                "kind": "max_positions_capped_at_one",
                "node_ids": [nid for nid, _ in max_positions_ids],
                "hint": (
                    "max-positions node requests >1 concurrent position, but "
                    "the engine currently enforces a single position per "
                    "instrument as a hard constraint regardless. The node has "
                    "no effect until pyramiding support lands. Either set "
                    "max_count=1 (silences the misleading config) or remove "
                    "the node."
                ),
            })

    # ── Exit-mix sanity finding ───────────────────────────────────────
    # When one exit pathway (time-exit, stop-loss, take-profit, signal)
    # dominates >90% of exits on a strategy that has multiple exit
    # nodes configured, surface the asymmetry. Real strategies usually
    # show a 30/30/40-ish distribution; near-100% on one pathway
    # signals either a graph-wiring issue or a parameter set that
    # makes the other pathways unreachable (e.g. time-exit max_bars=2
    # so SL never gets a chance to fire).
    exit_diag = (telemetry or {}).get("exit_diagnostic") if telemetry else None
    if exit_diag and isinstance(exit_diag, dict):
        total = int(exit_diag.get("total") or 0)
        if total >= 10:  # need enough exits to be statistically meaningful
            buckets = {
                k: int(exit_diag.get(k) or 0)
                for k in ("stop_loss", "take_profit", "signal", "time_exit", "max_dd")
            }
            dominant = max(buckets, key=lambda k: buckets[k])
            dominant_count = buckets[dominant]
            if dominant_count >= int(total * 0.9):
                pct = dominant_count * 100 // max(total, 1)
                findings.append({
                    "kind": "exit_pathway_dominates",
                    "node_ids": [],
                    "hint": (
                        f"{pct}% of exits ({dominant_count}/{total}) fired "
                        f"via {dominant.replace('_', '-')}. Other exit "
                        f"pathways are configured but rarely engaging. "
                        f"Common causes: time-exit max_bars is too short "
                        f"for SL/TP to fire, ATR multiplier on SL/TP is "
                        f"too wide for the timeframe, or the data range "
                        f"has unusual volatility characteristics. Check "
                        f"the position log — if exit prices are BEYOND "
                        f"the configured SL/TP levels, that's a parameter "
                        f"calibration issue, not an engine bug."
                    ),
                })

    return findings


def format_audit_findings_for_prompt(findings: list[dict[str, Any]]) -> str:
    """Render the audit findings into a markdown block the LLM can read.

    Returns an empty string if there are no findings — the caller can
    use the truthiness to skip injecting the section entirely.
    """
    if not findings:
        return ""
    lines: list[str] = [
        "## Audit findings — fix these specifically",
        "",
        "An automated audit of the current graph flagged the issues below. "
        "They are real and actionable — when modifying the graph, address "
        "every one of them. Don't claim a fix without actually re-wiring "
        "or removing the named node.",
        "",
    ]
    for f in findings:
        kind = f.get("kind", "?")
        ids = f.get("node_ids") or []
        hint = f.get("hint", "")
        if kind == "ignored_params":
            details = f.get("details") or []
            id_list = ", ".join(
                f"`{d['node_id']}` ({d['node_type']}: {', '.join(d['ignored_keys'])})"
                for d in details
            )
        elif ids:
            id_list = ", ".join(f"`{nid}`" for nid in ids)
        else:
            id_list = "(no specific node id)"
        lines.append(f"- **{kind}** — {id_list}")
        if hint:
            lines.append(f"  {hint}")
    lines.append("")
    return "\n".join(lines)


def audit_strategy(graph: dict[str, Any], *, strategy_id: int | str | None = None) -> dict[str, Any]:
    """Return a full audit of a strategy graph.

    Caller is responsible for compiling the graph beforehand if they want
    to surface compile errors — this function is graph-shape agnostic and
    will audit even an invalid graph (orphan nodes count as "would not be
    used by the engine," even though the engine might reject the graph).

    The product backend's `chat_context` section (claw-workspace inspection
    via product ``app.ai.*`` modules) is not included in the standalone
    harness — `strategy_id` is accepted for call-compatibility but the
    audit always skips that section.
    """
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict)]
    edges = graph.get("edges") or []

    feed_nodes = [n for n in nodes if n.get("type") == "price-feed"]
    if feed_nodes:
        feed_params = (feed_nodes[0].get("data") or {}).get("params") or {}
        data_audit = _audit_data(feed_params)
    else:
        data_audit = {"error": "no price-feed node — engine will reject the strategy"}

    param_audit = _audit_params(nodes)
    wiring_audit = _audit_wiring(nodes, edges)
    # The chat-context audit (claw-workspace inspection via product
    # ``app.ai.*`` modules) is product-only and not included in the
    # standalone harness.
    chat_context_audit: dict[str, Any] | None = None

    # Summary rollups for one-glance interpretation.
    nodes_with_ignored = [p for p in param_audit if p["ignored_keys"]]
    nodes_unknown = [p for p in param_audit if p["status"] == "unknown_node_type"]
    summary = {
        "total_nodes": len(nodes),
        "total_edges": len(edges),
        "all_params_used": not nodes_with_ignored and not nodes_unknown,
        "nodes_with_ignored_params": len(nodes_with_ignored),
        "nodes_with_unknown_type": len(nodes_unknown),
        "orphan_nodes": len(wiring_audit["orphan_node_ids"]),
        "unreachable_nodes": len(wiring_audit["unreachable_from_feed_ids"]),
        "not_on_signal_path": len(wiring_audit["not_on_signal_path_ids"]),
        "data_will_be_real": (
            "error" not in data_audit
            and data_audit["tf_known_to_engine"]
        ),
    }
    if chat_context_audit:
        summary["chat_has_backtest_data"] = chat_context_audit["backtest_summary_available"]
        summary["chat_has_conversation_history"] = chat_context_audit["conversation_history_available"]
        summary["chat_session_persisted"] = chat_context_audit["chat_session_available"]

    out: dict[str, Any] = {
        "summary": summary,
        "data": data_audit,
        "params": param_audit,
        "wiring": wiring_audit,
        # Raw nodes passed through so audit_findings_summary can run
        # semantic checks (trailing-stop activation gap, max-positions
        # capped at one) without re-parsing the graph. Compact enough
        # to fit in the same response. (additions from LLM-to-IR audit)
        "nodes_for_findings": [
            {
                "id": n.get("id"),
                "type": n.get("type"),
                "data": {"params": (n.get("data") or {}).get("params") or {}},
            }
            for n in nodes
        ],
        # Live engine view — the EXACT IR shape + var bindings the
        # backtest engine receives. Lets the operator (or a remote
        # helper) see what got compiled vs what's on the canvas, and
        # spot silent drops (unknown node types, edges into ignored
        # handles, etc.) without re-running anything.
        "live_engine_view": _build_live_engine_view(graph),
    }
    if chat_context_audit is not None:
        out["chat_context"] = chat_context_audit
    return out


def _build_live_engine_view(graph: dict[str, Any]) -> dict[str, Any]:
    """Compile the graph and surface what the engine actually receives.

    Returned dict shape:
      * compiled_ir — bucket-by-bucket (price_feeds / indicators /
        conditions / logic_gates / signals / sizing / risk / execution)
        with the exact dicts the engine iterates each bar.
      * edge_resolutions — for every wired input handle, the upstream
        var_name() key the engine looks up in self._vars. Lets the
        operator confirm that "rsi → threshold-cross.value" produced
        the var key the threshold-cross code reads.
      * processing_order — topological order of node ids.
      * node_count_per_bucket — sanity-check headline numbers.

    Returns `{"error": "..."}` when compilation fails — that's itself
    useful diagnostic data ("the graph validates but doesn't compile").
    """
    try:
        from harness_core.compiler.compiler import compile_graph, var_name
    except Exception as exc:  # noqa: BLE001
        return {"error": f"compiler import failed: {exc}"}

    try:
        compiled = compile_graph(graph, strategy_id="audit-view")
    except Exception as exc:  # noqa: BLE001
        return {"error": f"compile failed: {exc}"}

    edge_resolutions: list[dict[str, Any]] = []
    for (target, t_handle), (source, s_handle) in (compiled.edges_by_target or {}).items():
        try:
            engine_key = var_name(source, s_handle)
        except Exception:  # noqa: BLE001
            engine_key = None
        edge_resolutions.append({
            "target": target,
            "target_handle": t_handle,
            "source": source,
            "source_handle": s_handle,
            "engine_var_key": engine_key,
        })

    return {
        "compiled_ir": {
            "strategy_id": compiled.strategy_id,
            "asset_class": compiled.asset_class,
            "venue": compiled.venue,
            "symbols": compiled.symbols,
            "data_source": compiled.data_source,
            "adjustment_mode": compiled.adjustment_mode,
            "extended_hours": compiled.extended_hours,
            "stock_session": compiled.stock_session,
            "price_feeds": compiled.price_feeds,
            "constants": compiled.constants,
            "indicators": compiled.indicators,
            "conditions": compiled.conditions,
            "logic_gates": compiled.logic_gates,
            "signals": compiled.signals,
            "sizing": compiled.sizing,
            "risk": compiled.risk,
            "execution": compiled.execution,
        },
        "processing_order": list(compiled.order or []),
        "edge_resolutions": edge_resolutions,
        "node_count_per_bucket": {
            "price_feeds": len(compiled.price_feeds),
            "indicators": len(compiled.indicators),
            "conditions": len(compiled.conditions),
            "logic_gates": len(compiled.logic_gates),
            "signals": len(compiled.signals),
            "sizing": len(compiled.sizing),
            "risk": len(compiled.risk),
            "execution": len(compiled.execution),
        },
    }
