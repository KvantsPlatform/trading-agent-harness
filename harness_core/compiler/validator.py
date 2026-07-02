from __future__ import annotations

import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from harness_core.config import SHARED_DIR
from harness_core.strategy_metadata import (
    STOCK_ASSET_CLASS,
    STOCK_VENUE,
    StrategyMetadata,
    extract_graph_metadata,
    is_stock_unsupported_node_type,
)


class ValidationError(Exception):
    def __init__(self, code: str, message: str, node_ids: list[str] | None = None, edge_ids: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.node_ids = node_ids or []
        self.edge_ids = edge_ids or []

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "node_ids": self.node_ids, "edge_ids": self.edge_ids}


_CATALOG: dict[str, Any] | None = None
_DYNAMIC_SELECT_PARAMS: set[tuple[str, str]] = {
    # These are catalog dropdowns in the UI, but runtime/data adapters accept
    # broader values: e.g. BTC/USDT vs BTC/USDT:USDT, stock symbols, Alpaca
    # timeframe aliases, and venues from the live venue catalog.
    ("price-feed", "asset"),
    ("price-feed", "timeframe"),
    ("price-feed", "exchange"),
    # Admin/user model routing accepts aliases and provider slugs beyond the
    # small UI dropdown. The decision-review bridge resolves/validates them.
    ("llm-decision-review", "model"),
}
_LEGACY_SELECT_ALIASES: dict[tuple[str, str], set[Any]] = {
    # Older graphs and tests used "percentage"; the engines treat any
    # non-ATR stop/take-profit mode as fixed_pct, so keep this alias valid.
    ("stop-loss", "type"): {"percentage"},
    ("take-profit", "type"): {"percentage"},
}


def load_catalog() -> dict[str, Any]:
    global _CATALOG
    if _CATALOG is None:
        with open(SHARED_DIR / "node-catalog.json") as f:
            _CATALOG = json.load(f)
    return _CATALOG


def get_node_spec(node_type: str) -> dict[str, Any] | None:
    catalog = load_catalog()
    for n in catalog["nodes"]:
        if n["type"] == node_type:
            return n
    return None


def validate_graph(graph: dict[str, Any]) -> None:
    if "schema_version" not in graph:
        raise ValidationError("SCHEMA_OUTDATED", "Graph is missing schema_version")

    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    strategy_metadata = extract_graph_metadata(graph)

    if not nodes:
        raise ValidationError("NO_DATA_SOURCE", "Graph has no nodes")

    # ── Per-node ID checks: duplicates + missing required fields ────
    # Done BEFORE the {set comprehension} below so the set doesn't
    # silently dedup duplicate IDs and hide them from the user.
    # (finding 8 in the LLM-to-IR fidelity audit)
    _check_node_shape(nodes, asset_class=strategy_metadata.asset_class)

    node_ids = {n["id"] for n in nodes}
    node_by_id = {n["id"]: n for n in nodes}

    # ── Edge shape: every edge needs source, target, sourceHandle,
    # targetHandle BEFORE compile_graph tries to read those keys.
    # Without this, compile_graph throws KeyError and the frontend
    # sees a 500 instead of a clean validation error. (finding 5)
    _check_edge_shape(edges, node_ids)

    # Cycles first — a cycle is the most structurally fundamental
    # violation; it can manifest AS a duplicate-edge collision in
    # some shapes, so checking cycles first keeps error messages
    # aimed at the right root cause.
    _check_cycles(nodes, edges)

    # ── Duplicate-edge collision: two edges into (target, targetHandle)
    # silently overwrote each other in compile_graph's dict assignment.
    # Reject up-front. (finding 2)
    _check_edge_collisions(edges)

    _check_type_compat(nodes, edges)
    _check_param_option_values(nodes, strategy_metadata)
    _check_semantic_param_misuse(nodes)
    # Cross-sectional baskets (World 4 / T3) are a different shape — no price-feed,
    # entry/stop or sizing nodes; the portfolio engine handles ranking + rebalance.
    # Validate their own structure and skip the directional-strategy mandates.
    if any(n["type"] == "cross-sectional-momentum" for n in nodes):
        _check_cross_sectional(nodes, edges)
        return

    # Delta-neutral carry (World 2 / T2) is also its own shape: a single
    # delta-neutral-carry node, no price-feed/entry/stop (the two-leg engine
    # handles spot+perp + funding). Just require the node to be present + singular.
    if any(n["type"] == "delta-neutral-carry" for n in nodes):
        if [n["type"] for n in nodes].count("delta-neutral-carry") != 1:
            raise ValidationError("NO_SIGNAL", "Need exactly one delta-neutral-carry node")
        return

    # Relative-value pairs trade (World 3): a single pairs-trade node, two-leg
    # engine handles both legs + the spread.
    if any(n["type"] == "pairs-trade" for n in nodes):
        if [n["type"] for n in nodes].count("pairs-trade") != 1:
            raise ValidationError("NO_SIGNAL", "Need exactly one pairs-trade node")
        return

    _check_mandatory(nodes, node_by_id)
    _check_required_semantic_wiring(nodes, edges)
    _check_stock_metadata(nodes, strategy_metadata)
    _check_economic_sanity(nodes)
    # Refuse multi-instance singletons — the engine reads only the
    # first; the user almost certainly didn't intend that. (finding 6)
    _check_multi_singleton(nodes)


def _check_node_shape(nodes: list[dict[str, Any]], *, asset_class: str | None = None) -> None:
    """Reject nodes missing required fields and reject duplicate IDs.

    Finding 8 in the LLM-to-IR audit: a duplicate node id passed the old
    validator (the {n["id"] for n in nodes} set dedups silently), then
    the compiler processed both, causing collision-prone state. Now we
    raise DUPLICATE_NODE_ID with the offending ids so the user sees the
    real problem instead of mysterious downstream behaviour.

    Also catches:
      * missing `id` (would crash compiler at first access)
      * missing `type` (would crash on _category_of)
    """
    seen_ids: set[str] = set()
    duplicates: list[str] = []
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            raise ValidationError(
                "INVALID_NODE_SHAPE",
                f"Node at index {i} is not an object",
            )
        if "id" not in n or not isinstance(n["id"], str) or not n["id"]:
            raise ValidationError(
                "INVALID_NODE_SHAPE",
                f"Node at index {i} is missing 'id'",
            )
        if "type" not in n or not isinstance(n["type"], str) or not n["type"]:
            raise ValidationError(
                "INVALID_NODE_SHAPE",
                f"Node {n['id']} is missing 'type'",
                node_ids=[n["id"]],
            )
        if n["id"] in seen_ids:
            duplicates.append(n["id"])
        seen_ids.add(n["id"])

    if duplicates:
        raise ValidationError(
            "DUPLICATE_NODE_ID",
            f"Duplicate node id(s): {', '.join(sorted(set(duplicates)))}. "
            "Each node id must be unique within the graph.",
            node_ids=sorted(set(duplicates)),
        )

    # Unknown node types: refuse outright. The old behaviour was for the
    # compiler's _category_of to silently route them to "unknown" and
    # drop the node from the IR — the user got a "compiled" strategy
    # that silently lacked a node they wired up. (finding 3)
    catalog = load_catalog()
    known_types = {n.get("type") for n in catalog.get("nodes", []) if n.get("type")}
    unknown = [
        n["id"]
        for n in nodes
        if n["type"] not in known_types and n["type"] != "pine-custom"
    ]
    if unknown:
        if asset_class == STOCK_ASSET_CLASS:
            stock_unsupported = sorted({
                n["type"]
                for n in nodes
                if n["id"] in unknown and is_stock_unsupported_node_type(n["type"])
            })
            if stock_unsupported:
                raise ValidationError(
                    "UNSUPPORTED_STOCK_NODE",
                    "Stock strategies do not support perp-only nodes: "
                    + ", ".join(stock_unsupported),
                    node_ids=[
                        n["id"]
                        for n in nodes
                        if n["type"] in stock_unsupported
                    ],
                )
        unknown_types = sorted({
            n["type"]
            for n in nodes
            if n["type"] not in known_types and n["type"] != "pine-custom"
        })
        raise ValidationError(
            "UNKNOWN_NODE_TYPE",
            f"Node type(s) not in the catalog: {', '.join(unknown_types)}. "
            "Check for typos (catalog uses hyphenated names like "
            "'bollinger-bands', not 'bollinger_bands').",
            node_ids=unknown,
        )

    for n in nodes:
        if n["type"] == "pine-custom":
            _custom_spec_from_node(n)


def _check_edge_shape(edges: list[dict[str, Any]], node_ids: set[str]) -> None:
    """Reject edges missing required fields BEFORE compile_graph reads
    them. Without this, missing `targetHandle` crashes compile_graph
    with KeyError → 500 from the API, no actionable error for the user.
    (finding 5)

    `id` is OPTIONAL — older test fixtures and historical strategies
    omit it (the canvas auto-generates one), and the compiler/engine
    never read it. We synthesize an index-based label for error
    messages instead.
    """
    for i, e in enumerate(edges):
        if not isinstance(e, dict):
            raise ValidationError(
                "INVALID_EDGE_SHAPE",
                f"Edge at index {i} is not an object",
            )
        # Required: the four handle/endpoint fields the compiler reads.
        for required in ("source", "target", "sourceHandle", "targetHandle"):
            if required not in e or not isinstance(e[required], str) or not e[required]:
                edge_label = e.get("id") or f"<index {i}>"
                raise ValidationError(
                    "INVALID_EDGE_SHAPE",
                    f"Edge {edge_label} is missing '{required}'",
                    edge_ids=[e.get("id")] if e.get("id") else [],
                )
        # Endpoint existence — pre-existing behaviour preserved.
        edge_label = e.get("id") or f"<index {i}>"
        edge_id_list = [e["id"]] if e.get("id") else []
        if e["source"] not in node_ids:
            raise ValidationError(
                "INVALID_PARAMETER",
                f"Edge {edge_label} source {e['source']} not found",
                edge_ids=edge_id_list,
            )
        if e["target"] not in node_ids:
            raise ValidationError(
                "INVALID_PARAMETER",
                f"Edge {edge_label} target {e['target']} not found",
                edge_ids=edge_id_list,
            )


def _check_edge_collisions(edges: list[dict[str, Any]]) -> None:
    """Refuse multiple edges into the same (target, targetHandle).

    Finding 2: the compiler's `edges_by_target[(target, handle)] = ...`
    is a dict assignment — the second edge silently overwrote the
    first, with no warning anywhere. The visual canvas allows only one
    edge per input handle, so this only ever happens via LLM error.
    Catch it explicitly so the user sees "edge X collides with edge Y
    on the same input" rather than "my strategy silently doesn't fire."
    """
    seen: dict[tuple[str, str], str] = {}   # (target, handle) → edge label of first
    collisions: list[tuple[str, str, str]] = []  # (edge1, edge2, where)
    for i, e in enumerate(edges):
        key = (e["target"], e["targetHandle"])
        # `id` is optional; synthesize when missing so error messages
        # still pinpoint the right edge.
        edge_label = e.get("id") or f"<index {i}>"
        if key in seen:
            collisions.append((seen[key], edge_label, f"{e['target']}.{e['targetHandle']}"))
        else:
            seen[key] = edge_label
    if collisions:
        descriptions = "; ".join(f"{e1} and {e2} both target {where}" for e1, e2, where in collisions)
        raise ValidationError(
            "DUPLICATE_EDGE_TARGET",
            f"Multiple edges into the same input handle: {descriptions}. "
            "Each input handle accepts exactly one source — keep the one "
            "you want, remove the other.",
            edge_ids=[c[1] for c in collisions if not c[1].startswith("<")],
        )


def _check_multi_singleton(nodes: list[dict[str, Any]]) -> None:
    """Reject multiple instances of single-purpose nodes.

    The engine reads only `[...][0]` for these types — duplicates are
    silently dropped at runtime (finding 6). The user almost certainly
    intends one of:
      (a) replace existing with new — should have removed the old one
      (b) use both — engine doesn't support this; would need rearchitect
    Either way, the silent-pick-first behaviour is the worst outcome.

    Refusing forces the user (or LLM) to make the choice explicit.
    """
    # Strict singletons: only one instance permitted, period. The engine
    # reads only `[...][0]` for each of these — duplicates would silently
    # collide. price-feed is NOT in this set: as of Task 1.4 the Pine
    # importer + multi-feed strategies (e.g. higher-TF trend filter) need
    # to wire multiple feeds. The price-feed scope check below catches
    # the truly-duplicate case `(asset, timeframe, exchange)`.
    singleton_types = {
        "portfolio-state",
        "fixed-percentage", "atr-based-sizing", "volatility-target", "fixed-amount",
        "stop-loss", "take-profit", "time-exit", "trailing-stop",
        # Only one final LLM review per strategy — chaining two would
        # double-call the LLM for the same decision with no benefit.
        "llm-decision-review",
        "market-order", "limit-order",
    }
    counts: dict[str, list[str]] = {}
    for n in nodes:
        if n["type"] in singleton_types:
            counts.setdefault(n["type"], []).append(n["id"])
    over = {t: ids for t, ids in counts.items() if len(ids) > 1}
    if over:
        descriptions = "; ".join(
            f"{len(ids)}× {t} ({', '.join(ids[:3])}{'...' if len(ids) > 3 else ''})"
            for t, ids in over.items()
        )
        all_ids = [nid for ids in over.values() for nid in ids]
        raise ValidationError(
            "DUPLICATE_SINGLETON_NODE",
            f"Multiple instances of single-purpose node(s): {descriptions}. "
            "The engine reads only the first — keep one of each type, remove the rest.",
            node_ids=all_ids,
        )

    # Price-feed: dedupe by (asset, timeframe, exchange). Two feeds for
    # the same (asset, timeframe, exchange) tuple are pointless — same
    # data, two IDs — and would confuse the engine's per-feed bar
    # iteration. Two feeds for the same asset at different timeframes
    # is legitimate (multi-TF strategies, the Pine importer).
    feed_keys: dict[tuple[str, str, str], list[str]] = {}
    for n in nodes:
        if n["type"] != "price-feed":
            continue
        params = (n.get("data") or {}).get("params") or {}
        key = (
            str(params.get("asset", "")),
            str(params.get("timeframe", "")),
            str(params.get("exchange", "")),
        )
        feed_keys.setdefault(key, []).append(n["id"])
    feed_collisions = {k: ids for k, ids in feed_keys.items() if len(ids) > 1}
    if feed_collisions:
        descriptions = "; ".join(
            f"{len(ids)}× ({asset}/{tf}/{ex}): {', '.join(ids)}"
            for (asset, tf, ex), ids in feed_collisions.items()
        )
        all_ids = [nid for ids in feed_collisions.values() for nid in ids]
        raise ValidationError(
            "DUPLICATE_SINGLETON_NODE",
            f"Multiple price-feed nodes with identical (asset, timeframe, "
            f"exchange): {descriptions}. Keep one per unique tuple.",
            node_ids=all_ids,
        )


def _check_cycles(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    adj: dict[str, list[str]] = defaultdict(list)
    indeg: dict[str, int] = {n["id"]: 0 for n in nodes}
    for e in edges:
        adj[e["source"]].append(e["target"])
        indeg[e["target"]] += 1

    queue = deque([nid for nid, d in indeg.items() if d == 0])
    visited = 0
    while queue:
        nid = queue.popleft()
        visited += 1
        for nxt in adj[nid]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)

    if visited != len(nodes):
        cycle_nodes = [nid for nid, d in indeg.items() if d > 0]
        raise ValidationError("CYCLE_DETECTED", "Graph contains a cycle", node_ids=cycle_nodes)


def _check_type_compat(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    node_by_id = {n["id"]: n for n in nodes}
    for i, e in enumerate(edges):
        src_node = node_by_id[e["source"]]
        tgt_node = node_by_id[e["target"]]
        src_spec = _node_spec_for_validation(src_node)
        tgt_spec = _node_spec_for_validation(tgt_node)
        if src_spec is None or tgt_spec is None:
            continue
        src_handle = next((o for o in src_spec["outputs"] if o["id"] == e["sourceHandle"]), None)
        tgt_handle = next((i for i in tgt_spec["inputs"] if i["id"] == e["targetHandle"]), None)
        if src_handle is None or tgt_handle is None:
            edge_label = e.get("id") or f"<index {i}>"
            raise ValidationError(
                "INVALID_PARAMETER",
                f"Edge {edge_label} handle not found",
                edge_ids=[e["id"]] if e.get("id") else [],
            )
        if src_handle["dataType"] != tgt_handle["dataType"]:
            compatible = _compatible_types(src_handle["dataType"], tgt_handle["dataType"])
            if not compatible:
                edge_label = e.get("id") or f"<index {i}>"
                raise ValidationError(
                    "TYPE_MISMATCH",
                    f"Edge {edge_label}: {src_handle['dataType']} → {tgt_handle['dataType']}",
                    edge_ids=[e["id"]] if e.get("id") else [],
                )


def _compatible_types(src: str, tgt: str) -> bool:
    if src == tgt:
        return True
    if src == "sized" and tgt == "guarded":
        return True
    if src == "guarded" and tgt == "sized":
        return True
    if src == "ohlcv" and tgt == "scalar":
        return True
    return False


def _check_required_semantic_wiring(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """Reject runtime-required inputs that the catalog cannot mark globally required."""
    incoming = {(e["target"], e["targetHandle"]) for e in edges}
    for node in nodes:
        if node["type"] == "atr-based-sizing" and (node["id"], "atr") not in incoming:
            raise ValidationError(
                "MISSING_INPUT",
                f"Node {node['id']}: ATR Sizing requires an ATR indicator connected to its atr input.",
                node_ids=[node["id"]],
            )
        if node["type"] == "volatility-target" and (node["id"], "volatility") not in incoming:
            raise ValidationError(
                "MISSING_INPUT",
                f"Node {node['id']}: Volatility Target sizing requires a realised-volatility indicator connected to its volatility input.",
                node_ids=[node["id"]],
            )


def _runtime_params(node: dict[str, Any]) -> dict[str, Any]:
    data_params = (node.get("data") or {}).get("params") or {}
    root_params = node.get("params") if isinstance(node.get("params"), dict) else {}
    merged = {**root_params, **data_params}
    out: dict[str, Any] = {}
    for key, value in merged.items():
        if isinstance(value, dict) and "value" in value:
            out[key] = value["value"]
        else:
            out[key] = value
    return out


def _check_param_option_values(nodes: list[dict[str, Any]], strategy_metadata: StrategyMetadata) -> None:
    """Reject unsupported select values before the engine silently defaults/no-ops.

    This catches graph authoring mistakes such as threshold-cross.direction
    = "cross_below" or trailing-stop.type = "atr_based". Those values are
    syntactically ordinary strings, but the engine only executes the catalog
    options.
    """
    for node in nodes:
        if node["type"] == "pine-custom":
            continue
        spec = get_node_spec(node["type"])
        if spec is None:
            continue
        params = _runtime_params(node)
        param_specs = spec.get("params") or {}
        if not isinstance(param_specs, dict):
            continue
        for param_name, param_spec in param_specs.items():
            if not isinstance(param_spec, dict) or param_spec.get("type") != "select":
                continue
            if param_name not in params:
                continue
            key = (node["type"], param_name)
            if key in _DYNAMIC_SELECT_PARAMS:
                continue
            options = param_spec.get("options")
            if not isinstance(options, list):
                continue
            value = params[param_name]
            if value in _LEGACY_SELECT_ALIASES.get(key, set()):
                continue
            if value not in options:
                allowed = ", ".join(repr(option) for option in options)
                raise ValidationError(
                    "INVALID_PARAMETER",
                    f"Node {node['id']}: parameter {param_name} has unsupported value {value!r}; allowed values are {allowed}.",
                    node_ids=[node["id"]],
                )


def _check_semantic_param_misuse(nodes: list[dict[str, Any]]) -> None:
    """Reject common param/name mismatches that otherwise change behavior."""
    for node in nodes:
        params = _runtime_params(node)
        if node["type"] == "fixed-percentage" and "size_usd" in params and "size_pct" not in params:
            raise ValidationError(
                "INVALID_PARAMETER",
                f"Node {node['id']}: fixed-percentage ignores size_usd. Use fixed-amount with amount_usd for fixed-dollar sizing.",
                node_ids=[node["id"]],
            )


def _node_spec_for_validation(node: dict[str, Any]) -> dict[str, Any] | None:
    if node.get("type") == "pine-custom":
        return _custom_spec_from_node(node)
    return get_node_spec(node["type"])


def _custom_spec_from_node(node: dict[str, Any]) -> dict[str, Any]:
    """Build a validator-compatible spec from a pine-custom signature.

    Custom Pine nodes have dynamic ports inferred from source code, so they
    cannot live in the static node catalog. The importer stores the signature
    on the node params; validation uses it exactly like a catalog spec.
    """
    # Signature lives under data.params.signature (canonical) OR
    # data.signature (flat shape used by the plan's Task 14.1 snippet
    # and some importer paths). Read params first so nested wins on tie.
    data = node.get("data") or {}
    nested = data.get("params") if isinstance(data.get("params"), dict) else {}
    signature = nested.get("signature")
    if not isinstance(signature, dict):
        signature = data.get("signature")
    if not isinstance(signature, dict):
        raise ValidationError(
            "INVALID_PARAMETER",
            f"Custom Pine node {node['id']} is missing signature metadata",
            node_ids=[node["id"]],
        )

    def convert_ports(raw_ports: Any, direction: str) -> list[dict[str, Any]]:
        if not isinstance(raw_ports, list):
            raise ValidationError(
                "INVALID_PARAMETER",
                f"Custom Pine node {node['id']} signature.{direction} must be a list",
                node_ids=[node["id"]],
            )
        ports: list[dict[str, Any]] = []
        for i, port in enumerate(raw_ports):
            if not isinstance(port, dict):
                raise ValidationError(
                    "INVALID_PARAMETER",
                    f"Custom Pine node {node['id']} signature.{direction}[{i}] is not an object",
                    node_ids=[node["id"]],
                )
            name = port.get("name")
            dtype = port.get("dataType", port.get("type"))
            if not isinstance(name, str) or not name:
                raise ValidationError(
                    "INVALID_PARAMETER",
                    f"Custom Pine node {node['id']} signature.{direction}[{i}] is missing name",
                    node_ids=[node["id"]],
                )
            if dtype == "condition":
                dtype = "boolean"
            if dtype == "series":
                dtype = "scalar"
            if dtype not in {"ohlcv", "scalar", "boolean", "signal", "sized", "guarded", "portfolio", "execution"}:
                raise ValidationError(
                    "INVALID_PARAMETER",
                    f"Custom Pine node {node['id']} signature.{direction}[{i}] has invalid type {dtype!r}",
                    node_ids=[node["id"]],
                )
            ports.append({"id": name, "label": str(port.get("label") or name), "dataType": dtype})
        return ports

    return {
        "type": "pine-custom",
        "inputs": convert_ports(signature.get("inputs", []), "inputs"),
        "outputs": convert_ports(signature.get("outputs", []), "outputs"),
    }


def _check_mandatory(nodes: list[dict[str, Any]], node_by_id: dict[str, dict[str, Any]]) -> None:
    types = {n["type"] for n in nodes}

    if "price-feed" not in types:
        raise ValidationError("NO_DATA_SOURCE", "Strategy must have a price-feed node")

    entry_nodes = {"entry-long", "entry-short", "flip-position"}
    if not (types & entry_nodes):
        raise ValidationError("NO_SIGNAL", "Strategy must have an entry signal node")

    if "stop-loss" not in types and "trailing-stop" not in types:
        raise ValidationError("NO_RISK_CONTROL", "Every strategy must have a stop-loss or trailing-stop node")

    sizing_nodes = {"fixed-percentage", "atr-based-sizing", "volatility-target", "fixed-amount"}
    if not (types & sizing_nodes):
        raise ValidationError("NO_SIGNAL", "Strategy must have a sizing node")

    execution_nodes = {"market-order", "limit-order"}
    if not (types & execution_nodes):
        raise ValidationError("NO_SIGNAL", "Strategy must have an execution node")

    for n in nodes:
        if n["type"] == "formula":
            from harness_core.compiler.sandbox import SandboxError, validate_formula

            expr = n.get("data", {}).get("params", {}).get("expression", "")
            if expr:
                try:
                    validate_formula(expr)
                except SandboxError as e:
                    raise ValidationError(
                        "INVALID_PARAMETER",
                        f"Node {n['id']}: formula sandbox rejected — {e}",
                        node_ids=[n["id"]],
                    ) from e


def _check_cross_sectional(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """Structural checks for a World-4 cross-sectional basket."""
    types = [n["type"] for n in nodes]
    uni = [n for n in nodes if n["type"] == "universe"]
    if not uni:
        raise ValidationError("NO_DATA_SOURCE", "Cross-sectional strategy must have a universe node")
    if types.count("cross-sectional-momentum") != 1:
        raise ValidationError("NO_SIGNAL", "Cross-sectional strategy needs exactly one cross-sectional-momentum node")
    # the universe must feed the momentum node
    xsm = next(n for n in nodes if n["type"] == "cross-sectional-momentum")
    wired = any(e["target"] == xsm["id"] and e["targetHandle"] == "universe" for e in edges)
    if not wired:
        raise ValidationError("NO_DATA_SOURCE", "The universe must be wired into the cross-sectional-momentum node")
    p = (xsm.get("data", {}) or {}).get("params", {}) or {}
    assets = (uni[0].get("data", {}) or {}).get("params", {}).get("assets", []) or []
    top_n = int(p.get("top_n", 3) or 0)
    bottom_n = int(p.get("bottom_n", 0) or 0)
    if top_n < 1:
        raise ValidationError("INVALID_PARAMETER", "cross-sectional-momentum top_n must be >= 1", node_ids=[xsm["id"]])
    if assets and top_n + bottom_n > len(assets):
        raise ValidationError(
            "INVALID_PARAMETER",
            f"top_n+bottom_n ({top_n + bottom_n}) exceeds universe size ({len(assets)})",
            node_ids=[xsm["id"]],
        )


def _check_economic_sanity(nodes: list[dict[str, Any]]) -> None:
    if len(nodes) > 200:
        raise ValidationError("ECONOMIC_INSANITY", "Graph exceeds 200 nodes")

    for n in nodes:
        if n["type"] in {"fixed-percentage", "atr-based-sizing"}:
            params = n.get("data", {}).get("params", {})
            size_pct = float(params.get("size_pct", params.get("risk_pct", 2)))
            leverage = int(params.get("leverage", 1))
            if size_pct * leverage > 100:
                raise ValidationError(
                    "ECONOMIC_INSANITY",
                    f"Node {n['id']}: leverage × size exceeds 100% equity",
                    node_ids=[n["id"]],
                )
        if n["type"] == "stop-loss":
            params = n.get("data", {}).get("params", {})
            dist = float(params.get("distance", 3))
            # Round-trip taker cost in bps, builder fee folded in (base 11).
            from harness_core.engine.fees import round_trip_cost_bps

            fee_bps = round_trip_cost_bps()
            if (dist * 100) < (2 * fee_bps):
                raise ValidationError(
                    "ECONOMIC_INSANITY",
                    f"Node {n['id']}: stop distance < 2× round-trip fee",
                    node_ids=[n["id"]],
                )


def _check_stock_metadata(nodes: list[dict[str, Any]], strategy_metadata: StrategyMetadata) -> None:
    if strategy_metadata.asset_class != STOCK_ASSET_CLASS:
        return

    if strategy_metadata.venue and strategy_metadata.venue.lower() != STOCK_VENUE:
        raise ValidationError(
            "UNSUPPORTED_STOCK_PARAMETER",
            f"Stock strategies currently support venue {STOCK_VENUE} only.",
        )

    if not strategy_metadata.symbols:
        raise ValidationError(
            "INVALID_STOCK_METADATA",
            "Stock strategies require a symbol in graph metadata or the price-feed node.",
        )

    for node in nodes:
        if node["type"] == "price-feed":
            params = (node.get("data") or {}).get("params") or {}
            exchange = str(params.get("exchange") or params.get("venue") or "").strip().lower()
            if exchange and exchange != STOCK_VENUE:
                raise ValidationError(
                    "UNSUPPORTED_STOCK_PARAMETER",
                    f"Stock price-feed node {node['id']} must use the {STOCK_VENUE} venue.",
                    node_ids=[node["id"]],
                )
            symbol = str(params.get("symbol") or params.get("asset") or "").strip()
            if not symbol:
                raise ValidationError(
                    "INVALID_STOCK_METADATA",
                    f"Stock price-feed node {node['id']} is missing a symbol.",
                    node_ids=[node["id"]],
                )
        if node["type"] in {"fixed-percentage", "atr-based-sizing", "volatility-target", "fixed-amount"}:
            params = (node.get("data") or {}).get("params") or {}
            leverage = float(params.get("leverage", 1) or 1)
            if leverage > 1:
                raise ValidationError(
                    "UNSUPPORTED_STOCK_PARAMETER",
                    f"Stock sizing node {node['id']} cannot assume perp-style leverage above 1x.",
                    node_ids=[node["id"]],
                )

def topological_sort(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    adj: dict[str, list[str]] = defaultdict(list)
    indeg: dict[str, int] = {n["id"]: 0 for n in nodes}
    for e in edges:
        adj[e["source"]].append(e["target"])
        indeg[e["target"]] += 1

    queue = deque([nid for nid, d in indeg.items() if d == 0])
    order: list[str] = []
    while queue:
        nid = queue.popleft()
        order.append(nid)
        for nxt in adj[nid]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)

    node_by_id = {n["id"]: n for n in nodes}
    return [node_by_id[nid] for nid in order]
