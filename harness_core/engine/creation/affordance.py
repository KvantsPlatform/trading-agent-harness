from __future__ import annotations

import json
from collections import Counter
from typing import Any

from harness_core.config import SHARED_DIR


_RECIPE_SAFE_TYPES = {
    "price-feed",
    "portfolio-state",
    "rsi",
    "ema",
    "sma",
    "bollinger-bands",
    "atr",
    "threshold-cross",
    "crossover",
    "range-check",
    "confirmation",
    "entry-long",
    "entry-short",
    "fixed-percentage",
    "volatility-target",
    "stop-loss",
    "take-profit",
    "trailing-stop",
    "time-exit",
    "market-order",
}


def _load_catalog() -> dict[str, Any]:
    with open(SHARED_DIR / "node-catalog.json", encoding="utf-8") as fh:
        return json.load(fh)


def _handles(node: dict[str, Any], direction: str) -> list[dict[str, str | None]]:
    return [
        {"id": str(handle.get("id")), "data_type": handle.get("dataType")}
        for handle in node.get(direction, [])
    ]


def _params(node: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, spec in (node.get("params") or {}).items():
        if isinstance(spec, dict):
            result[key] = {
                "default": spec.get("default"),
                "type": spec.get("type"),
                "min": spec.get("min"),
                "max": spec.get("max"),
                "options": spec.get("options"),
            }
        else:
            result[key] = {"default": spec}
    return result


def _compatible_edges(nodes: list[dict[str, Any]]) -> list[dict[str, str]]:
    edges: list[dict[str, str]] = []
    for source in nodes:
        for out_handle in source.get("outputs", []):
            out_type = out_handle.get("dataType")
            if not out_type:
                continue
            for target in nodes:
                if source.get("type") == target.get("type") and source.get("category") == "data":
                    continue
                for in_handle in target.get("inputs", []):
                    if in_handle.get("dataType") == out_type:
                        edges.append({
                            "source_type": str(source["type"]),
                            "source_handle": str(out_handle["id"]),
                            "target_type": str(target["type"]),
                            "target_handle": str(in_handle["id"]),
                            "data_type": str(out_type),
                        })
    edges.sort(key=lambda e: (e["source_type"], e["target_type"], e["source_handle"], e["target_handle"]))
    return edges


def build_affordance_map() -> dict[str, Any]:
    """Return a compact catalog grammar for strategy-creation agents."""
    catalog = _load_catalog()
    nodes = catalog.get("nodes", [])
    categories = Counter(str(node.get("category", "unknown")) for node in nodes)
    summaries = [
        {
            "type": str(node["type"]),
            "label": node.get("label"),
            "category": node.get("category"),
            "inputs": _handles(node, "inputs"),
            "outputs": _handles(node, "outputs"),
            "params": _params(node),
            "recipe_safe": node.get("type") in _RECIPE_SAFE_TYPES,
        }
        for node in nodes
    ]

    return {
        "schema_version": "creation-affordances-v1",
        "node_count": len(nodes),
        "categories": dict(sorted(categories.items())),
        "nodes": summaries,
        "recipe_safe_nodes": [node for node in summaries if node["recipe_safe"]],
        "compatible_edges": _compatible_edges(nodes),
    }

