from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any


STOCK_ASSET_CLASS = "stock"
STOCK_VENUE = "alpaca"
DEFAULT_STOCK_DATA_SOURCE = "alpaca_market_data"
DEFAULT_STOCK_FEED = "iex"
_SEMANTIC_METADATA_KEYS = (
    "asset_class",
    "venue",
    "symbols",
    "data_source",
    "timeframe",
    "adjustment_mode",
    "extended_hours",
    "stock_session",
)


@dataclass
class StrategyMetadata:
    asset_class: str | None = None
    venue: str | None = None
    symbols: list[str] = field(default_factory=list)
    data_source: str | None = None
    timeframe: str | None = None
    adjustment_mode: str | None = None
    extended_hours: bool = False
    stock_session: dict[str, Any] = field(default_factory=dict)

    def to_compiled_fields(self) -> dict[str, Any]:
        return {
            "asset_class": self.asset_class,
            "venue": self.venue,
            "symbols": list(self.symbols),
            "data_source": self.data_source,
            "adjustment_mode": self.adjustment_mode,
            "extended_hours": bool(self.extended_hours),
            "stock_session": dict(self.stock_session),
        }

    def to_semantic_dict(self) -> dict[str, Any]:
        payload = {
            "asset_class": self.asset_class,
            "venue": self.venue,
            "symbols": list(self.symbols),
            "data_source": self.data_source,
            "timeframe": self.timeframe,
            "adjustment_mode": self.adjustment_mode,
            "extended_hours": bool(self.extended_hours),
            "stock_session": dict(self.stock_session),
        }
        return {
            key: value
            for key, value in payload.items()
            if value not in (None, "", [], {})
        }


def extract_graph_metadata(graph: dict[str, Any]) -> StrategyMetadata:
    metadata = graph.get("metadata")
    raw = metadata if isinstance(metadata, dict) else {}
    price_feed_params = _first_price_feed_params(graph)

    asset_class = _clean_str(raw.get("asset_class") or price_feed_params.get("asset_class"))
    venue = _clean_str(raw.get("venue") or price_feed_params.get("exchange") or price_feed_params.get("venue"))
    symbol = _clean_str(price_feed_params.get("symbol") or price_feed_params.get("asset"))
    symbols = _clean_symbols(raw.get("symbols"), fallback=symbol)
    timeframe = _clean_str(raw.get("timeframe") or price_feed_params.get("timeframe"))
    data_source = _clean_str(raw.get("data_source"))
    adjustment_mode = _clean_str(
        raw.get("adjustment_mode")
        or price_feed_params.get("adjustment_mode")
        or price_feed_params.get("adjustment")
    )
    extended_hours = _clean_bool(
        raw.get("extended_hours")
        if "extended_hours" in raw
        else price_feed_params.get("extended_hours")
    )
    feed = _clean_str(price_feed_params.get("feed"))
    stock_session = _normalize_stock_session(
        raw.get("stock_session"),
        timeframe=timeframe,
        feed=feed,
        extended_hours=extended_hours,
    )

    if asset_class == STOCK_ASSET_CLASS:
        venue = venue or STOCK_VENUE
        data_source = data_source or DEFAULT_STOCK_DATA_SOURCE
        if not feed and stock_session:
            feed = _clean_str(stock_session.get("feed"))
        stock_session = _normalize_stock_session(
            stock_session,
            timeframe=timeframe,
            feed=feed or DEFAULT_STOCK_FEED,
            extended_hours=extended_hours,
        )

    return StrategyMetadata(
        asset_class=asset_class or None,
        venue=venue or None,
        symbols=symbols,
        data_source=data_source or None,
        timeframe=timeframe or None,
        adjustment_mode=adjustment_mode or None,
        extended_hours=extended_hours,
        stock_session=stock_session,
    )


def apply_graph_metadata_overrides(
    graph: dict[str, Any],
    *,
    asset_class: str | None = None,
    venue: str | None = None,
    symbols: list[str] | None = None,
    data_source: str | None = None,
    adjustment_mode: str | None = None,
    extended_hours: bool | None = None,
    stock_session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    updated = copy.deepcopy(graph)
    raw = updated.get("metadata")
    metadata = dict(raw) if isinstance(raw, dict) else {}
    if asset_class is not None:
        metadata["asset_class"] = asset_class
    if venue is not None:
        metadata["venue"] = venue
    if symbols is not None:
        metadata["symbols"] = list(symbols)
    if data_source is not None:
        metadata["data_source"] = data_source
    if adjustment_mode is not None:
        metadata["adjustment_mode"] = adjustment_mode
    if extended_hours is not None:
        metadata["extended_hours"] = bool(extended_hours)
    if stock_session is not None:
        metadata["stock_session"] = dict(stock_session)

    extracted = extract_graph_metadata({**updated, "metadata": metadata})
    if extracted.asset_class == STOCK_ASSET_CLASS:
        if extracted.timeframe:
            metadata["timeframe"] = extracted.timeframe
        if extracted.venue:
            metadata.setdefault("venue", extracted.venue)
        if extracted.symbols:
            metadata.setdefault("symbols", list(extracted.symbols))
        if extracted.data_source:
            metadata.setdefault("data_source", extracted.data_source)
        if extracted.adjustment_mode:
            metadata.setdefault("adjustment_mode", extracted.adjustment_mode)
        metadata.setdefault("extended_hours", extracted.extended_hours)
        if extracted.stock_session:
            metadata["stock_session"] = dict(extracted.stock_session)

    if metadata:
        updated["metadata"] = metadata
    return updated


def semantic_graph_metadata(graph: dict[str, Any] | None) -> dict[str, Any]:
    if not graph or not isinstance(graph, dict):
        return {}

    raw = graph.get("metadata")
    if not isinstance(raw, dict):
        return {}

    extracted = extract_graph_metadata(graph)
    if extracted.asset_class == STOCK_ASSET_CLASS:
        return extracted.to_semantic_dict()

    filtered = {
        key: copy.deepcopy(raw[key])
        for key in _SEMANTIC_METADATA_KEYS
        if key in raw and raw[key] not in (None, "", [], {})
    }
    return filtered


def is_stock_graph(graph: dict[str, Any]) -> bool:
    return extract_graph_metadata(graph).asset_class == STOCK_ASSET_CLASS


def is_stock_unsupported_node_type(node_type: str) -> bool:
    normalized = str(node_type or "").strip().lower().replace("_", "-")
    if not normalized:
        return False
    if normalized == "funding-rate":
        return True
    return "funding" in normalized


def normalize_stock_price_feed_params(params: dict[str, Any], metadata: StrategyMetadata) -> dict[str, Any]:
    normalized = dict(params)
    symbol = _clean_str(normalized.get("symbol") or normalized.get("asset"))
    if symbol:
        normalized.setdefault("symbol", symbol)
        normalized.setdefault("asset", symbol)
    normalized.setdefault("asset_class", STOCK_ASSET_CLASS)
    if metadata.venue:
        normalized.setdefault("exchange", metadata.venue)
    if metadata.stock_session.get("feed"):
        normalized.setdefault("feed", metadata.stock_session["feed"])
    if metadata.adjustment_mode:
        normalized.setdefault("adjustment", metadata.adjustment_mode)
    normalized.setdefault("extended_hours", bool(metadata.extended_hours))
    return normalized


def _first_price_feed_params(graph: dict[str, Any]) -> dict[str, Any]:
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return {}
    for node in nodes:
        if not isinstance(node, dict) or node.get("type") != "price-feed":
            continue
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        params = data.get("params")
        if isinstance(params, dict):
            return params
    return {}


def _normalize_stock_session(
    value: Any,
    *,
    timeframe: str | None,
    feed: str | None,
    extended_hours: bool,
) -> dict[str, Any]:
    session = copy.deepcopy(value) if isinstance(value, dict) else {}
    if timeframe:
        session.setdefault("timeframe", timeframe)
    if feed:
        session.setdefault("feed", feed)
    session.setdefault("session", "extended" if extended_hours else "regular")
    return {key: item for key, item in session.items() if item not in (None, "", [], {})}


def _clean_symbols(value: Any, *, fallback: str | None = None) -> list[str]:
    items = value if isinstance(value, list) else []
    cleaned = [_clean_str(item) for item in items]
    symbols = [item for item in cleaned if item]
    if not symbols and fallback:
        return [fallback]
    return symbols


def _clean_str(value: Any) -> str:
    return str(value or "").strip()


def _clean_bool(value: Any) -> bool:
    return bool(value) if value is not None else False
