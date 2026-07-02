"""Stable fingerprint of a strategy graph's semantically-meaningful state.

Used as a freshness key across persisted artefacts:
  * LATEST_BACKTEST.md — header carries the hash so a stale summary
    (graph since edited) can be detected on next read.
  * Brain trades.parquet — each row carries the hash so re-running a
    backtest replaces the prior set instead of accumulating duplicates.
  * CONVERSATION.md — each turn header carries the hash so the seeder
    can annotate turns that discussed a different graph version.

What's hashed:
  - Node `id`, `type`, and `data.params` (sorted by id)
  - Edge `source`, `sourceHandle`, `target`, `targetHandle` (sorted)

What's deliberately excluded:
  - `position.x`, `position.y` — purely cosmetic, auto-laid-out
  - Edge `id` — auto-generated and not semantically meaningful
  - `schema_version` — versioning marker, doesn't affect behaviour
  - Any top-level metadata fields (`_disclaimer`, `_notes`, etc.)

Output: 16-char hex (first 16 of SHA-256). Short enough to inline in
markdown headers and parquet columns, long enough to make collision
probability negligible at our strategy count.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from harness_core.strategy_metadata import semantic_graph_metadata


def _canonical_node(n: dict[str, Any]) -> dict[str, Any]:
    """Reduce a node to its semantically-meaningful fields.

    The compiler's `_extract_params` accepts both `data.params` and
    root-level `params` (LLM-flat shape). We mirror that here so two
    graphs that compile to the same IR also hash to the same value.
    """
    params: dict[str, Any] = {}
    data = n.get("data") or {}
    if isinstance(data, dict):
        dp = data.get("params") or {}
        if isinstance(dp, dict):
            params.update(dp)
    root_params = n.get("params")
    if isinstance(root_params, dict):
        # data.params wins on conflict — same precedence as compiler.
        for k, v in root_params.items():
            params.setdefault(k, v)
    return {
        "id": n.get("id"),
        "type": n.get("type"),
        "params": params,
    }


def _canonical_edge(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": e.get("source"),
        "sourceHandle": e.get("sourceHandle"),
        "target": e.get("target"),
        "targetHandle": e.get("targetHandle"),
    }


def _graph_feature_set(graph: dict[str, Any] | None) -> set[str]:
    """Extract a stable, **structural** feature set from a graph.

    Each feature is one of:
      - `"n:<type>"`                  — a node by its TYPE only
      - `"e:<src_type>-><dst_type>"`  — an edge by the types of its endpoints

    Node IDs, x/y positions, and **parameter values are all excluded by
    design**. The founder's rule for contest dedup is: "tweaking a value
    inside a node (e.g. RSI period 14 -> 21) is not a new strategy".
    Two graphs with the same node *types* wired the same way are treated
    as the same logical strategy regardless of param choices.

    A genuinely new strategy must change the STRUCTURE — add or remove
    nodes, change a node's type, or change the wiring. Those are the
    only edits that move the similarity score below 1.0.
    """
    if not graph or not isinstance(graph, dict):
        return set()
    nodes = graph.get("nodes") or []
    if not isinstance(nodes, list) or not nodes:
        return set()
    edges = graph.get("edges") or []

    # Build id -> type lookup so edge features can name endpoint types.
    id_to_type: dict[str, str] = {}
    features: set[str] = set()
    for n in nodes:
        if not isinstance(n, dict):
            continue
        canon = _canonical_node(n)
        node_type = str(canon.get("type") or "?")
        node_id = str(canon.get("id") or "")
        id_to_type[node_id] = node_type
        features.add(f"n:{node_type}")

    if isinstance(edges, list):
        for e in edges:
            if not isinstance(e, dict):
                continue
            src = id_to_type.get(str(e.get("source") or ""), "?")
            dst = id_to_type.get(str(e.get("target") or ""), "?")
            features.add(f"e:{src}->{dst}")

    return features


def graph_similarity(a: dict[str, Any] | None, b: dict[str, Any] | None) -> float:
    """Jaccard similarity in [0.0, 1.0] between two strategy graphs.

    Uses the **structural** feature set produced by `_graph_feature_set`
    — typed nodes + typed edges only. Parameter values are deliberately
    excluded: changing RSI period 14 -> 21 does NOT lower the score.
    Identical graphs (or graphs that differ only in params / node IDs)
    return 1.0; two graphs with no overlapping structure return 0.0.

    The founder's "at least 10% different" rule for contest dedup
    translates to `graph_similarity(new, prev) <= 0.9`. Anything
    strictly above 0.9 counts as "too similar to a prior submission"
    and gets rejected — including the param-tweak-only case.

    Returns 1.0 if both graphs are empty / missing (vacuous match) so the
    caller can collapse that case with `>= 1.0` if it wants to treat
    "two empty graphs" as duplicates without an extra branch.
    """
    fa = _graph_feature_set(a)
    fb = _graph_feature_set(b)
    if not fa and not fb:
        return 1.0
    inter = len(fa & fb)
    union = len(fa | fb)
    if union == 0:
        return 0.0
    return inter / union


def graph_fingerprint(graph: dict[str, Any] | None) -> str:
    """Return a 16-char hex fingerprint of the graph's logic.

    Empty / missing graphs return `"empty-graph"` (a sentinel so
    callers can distinguish "no graph yet" from "graph but degenerate").

    The same graph with permuted node order or different x/y positions
    must produce the same fingerprint — node and edge lists are sorted
    before hashing.
    """
    if not graph or not isinstance(graph, dict):
        return "empty-graph"
    # PRD Req 7: a formula strategy stores a `{representation:"formula",
    # expression, config}` envelope in graph_json instead of a node graph. It
    # has no nodes/edges, so the graph hashing below would collapse every
    # formula to the "empty-graph" sentinel (colliding brain/journal/version
    # keys). Hash the alpha expression + config instead so each distinct
    # formula gets a stable, distinct fingerprint. Prefixed "formula:" so it
    # never collides with a graph hash.
    if graph.get("representation") == "formula":
        payload = json.dumps(
            {
                "expression": graph.get("expression", ""),
                "config": graph.get("config", {}) or {},
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return "formula:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    nodes = graph.get("nodes") or []
    edges = graph.get("edges") or []
    if not nodes:
        return "empty-graph"

    canon_nodes = [_canonical_node(n) for n in nodes if isinstance(n, dict)]
    canon_edges = [_canonical_edge(e) for e in edges if isinstance(e, dict)]

    # Sort by stringified JSON so the hash is independent of input
    # ordering — same logical graph, same hash, even if the LLM emits
    # the nodes in a different order.
    canon_nodes.sort(key=lambda n: json.dumps(n, sort_keys=True))
    canon_edges.sort(key=lambda e: json.dumps(e, sort_keys=True))

    payload = json.dumps(
        {
            "metadata": semantic_graph_metadata(graph),
            "nodes": canon_nodes,
            "edges": canon_edges,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
