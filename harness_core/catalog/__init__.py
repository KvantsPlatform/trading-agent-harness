"""Node-catalog access: the packaged node-catalog.json + strategy JSON reference.

The catalog directory defaults to the packaged ``harness_core/catalog/data``
and can be overridden with the ``HARNESS_CATALOG_DIR`` env var (resolved via
``harness_core.config.SHARED_DIR`` so vendored modules and this loader always
agree on the same directory).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from harness_core.config import SHARED_DIR

_CATALOG: dict[str, Any] | None = None
_REFERENCE: dict[str, Any] | None = None


def catalog_path() -> Path:
    """Absolute path of the node-catalog.json in use."""
    return SHARED_DIR / "node-catalog.json"


def reference_path() -> Path:
    """Absolute path of the strategy-json-reference.json in use."""
    return SHARED_DIR / "strategy-json-reference.json"


def load_catalog() -> dict[str, Any]:
    """Load (and module-cache) the node catalog."""
    global _CATALOG
    if _CATALOG is None:
        with open(catalog_path()) as f:
            _CATALOG = json.load(f)
    return _CATALOG


def load_strategy_json_reference() -> dict[str, Any]:
    """Load (and module-cache) the strategy JSON reference document."""
    global _REFERENCE
    if _REFERENCE is None:
        with open(reference_path()) as f:
            _REFERENCE = json.load(f)
    return _REFERENCE


def get_node_spec(node_type: str) -> dict[str, Any] | None:
    """Return the catalog spec for a node type, or None if unknown."""
    for node in load_catalog().get("nodes", []):
        if node.get("type") == node_type:
            return node
    return None
