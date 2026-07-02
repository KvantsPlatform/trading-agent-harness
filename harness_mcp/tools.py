"""The harness MCP tool surface.

28 tools covering the full strategy loop: catalog discovery, strategy CRUD,
graph mutation, validation, backtesting (single / multi-asset / sweep /
walk-forward), research gates, cost model, Pine import/export, the strategy
brain, and the creation gym (affordances / recipes / scoring / benchmark).

Everything is implemented against :mod:`harness_core.api` (transport-neutral
orchestration) and :mod:`harness_core.models` (standalone SQLAlchemy models).
Engine-shaped errors (:class:`harness_core.api.ApiError`,
``ValidationError``) come back as structured ``{"ok": false, "error": …}``
payloads instead of raised exceptions, so agents can read the failure and
self-correct without parsing tracebacks.

Heavy modules (engine, nautilus, pandas, pine parser) are imported inside
tool bodies — server startup stays fast and stdio clients connect instantly.
"""
from __future__ import annotations

import copy
import json
import os
import uuid
from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP

from harness_core import api
from harness_core.catalog import catalog_path, get_node_spec, load_catalog

# ── identity ──────────────────────────────────────────────────────────────────
# Single-operator server: stdio inherits the launching user's filesystem, and
# the HTTP transport is gated by one static bearer token. HARNESS_MCP_USER
# only labels rows (Strategy.origin stays "mcp"; MCPJob.user_id).


def _user_id() -> str:
    return os.getenv("HARNESS_MCP_USER", "local")


# ── shared helpers ────────────────────────────────────────────────────────────


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _strategy_to_dict(strategy: Any) -> dict[str, Any]:
    return {
        "id": strategy.id,
        "name": strategy.name,
        "description": strategy.description or "",
        "graph_json": strategy.graph(),
        "meta_json": strategy.meta(),
        "source": strategy.source,
        "origin": strategy.origin,
        "created_at": _iso(strategy.created_at),
        "updated_at": _iso(strategy.updated_at),
        "last_backtest": _last_backtest_summary(strategy),
    }


def _last_backtest_summary(strategy: Any) -> dict[str, Any] | None:
    if strategy.last_bt_at is None:
        return None
    return {
        "sharpe": strategy.last_bt_sharpe,
        "win_rate": strategy.last_bt_win_rate,
        "max_dd": strategy.last_bt_max_dd,
        "total_return": strategy.last_bt_total_return,
        "n_trades": strategy.last_bt_n_trades,
        "start": strategy.last_bt_start,
        "end": strategy.last_bt_end,
        "at": _iso(strategy.last_bt_at),
    }


def _strategy_summary(strategy: Any) -> dict[str, Any]:
    graph = strategy.graph()
    return {
        "id": strategy.id,
        "name": strategy.name,
        "description": strategy.description or "",
        "n_nodes": len(graph.get("nodes", [])),
        "n_edges": len(graph.get("edges", [])),
        "source": strategy.source,
        "origin": strategy.origin,
        "created_at": _iso(strategy.created_at),
        "updated_at": _iso(strategy.updated_at),
        "last_backtest": _last_backtest_summary(strategy),
    }


def _get_strategy_or_raise(strategy_id: int, db: Any) -> Any:
    from harness_core.models import Strategy

    strategy = db.get(Strategy, strategy_id)
    if strategy is None:
        raise ValueError(f"strategy not found: {strategy_id}")
    return strategy


def _empty_graph() -> dict[str, Any]:
    return {"schema_version": "1.0.0", "nodes": [], "edges": []}


def _default_params(node_type: str) -> dict[str, Any]:
    spec = _catalog_node(node_type)
    params = spec.get("params") or {}
    return {
        key: p.get("default")
        for key, p in params.items()
        if isinstance(p, dict) and "default" in p
    }


def _catalog_node(node_type: str) -> dict[str, Any]:
    spec = get_node_spec(node_type)
    if spec is None:
        raise ValueError(f"unknown node type: {node_type}")
    return spec


def _validate_graph_if_meaningful(graph: dict[str, Any]) -> None:
    """Strict-validate only graphs that contain a price-feed node.

    Lets agents save work-in-progress graphs (empty or partial) while still
    catching broken 'complete-looking' graphs at write time.
    """
    from harness_core.compiler.validator import ValidationError, validate_graph

    graph.setdefault("schema_version", "1.0.0")
    nodes = graph.get("nodes", [])
    strict = len(nodes) > 0 and any(
        isinstance(n, dict) and n.get("type") == "price-feed" for n in nodes
    )
    if not strict:
        return
    try:
        validate_graph(graph)
    except ValidationError as exc:
        raise ValueError(json.dumps(exc.to_dict())) from exc


def _save_graph(db: Any, strategy: Any, graph: dict[str, Any], *, validate: bool = False) -> Any:
    if validate:
        _validate_graph_if_meaningful(graph)
    strategy.graph_json = json.dumps(graph)
    db.commit()
    db.refresh(strategy)
    return strategy


def _node_ids(graph: dict[str, Any]) -> set[str]:
    return {str(n.get("id")) for n in graph.get("nodes", []) if isinstance(n, dict) and n.get("id")}


def _node_by_id(graph: dict[str, Any], node_id: str) -> dict[str, Any]:
    for node in graph.get("nodes", []):
        if isinstance(node, dict) and node.get("id") == node_id:
            return node
    raise ValueError(f"node not found: {node_id}")


def _handle_spec(node: dict[str, Any], handle_id: str, direction: str) -> dict[str, Any]:
    catalog_node = _catalog_node(str(node.get("type")))
    handles = catalog_node.get("outputs" if direction == "source" else "inputs", [])
    for handle in handles:
        if handle.get("id") == handle_id:
            return handle
    raise ValueError(f"{direction} handle {handle_id!r} not found on {node.get('type')}")


def _check_edge_compatibility(
    graph: dict[str, Any], source: str, source_handle: str, target: str, target_handle: str
) -> None:
    source_node = _node_by_id(graph, source)
    target_node = _node_by_id(graph, target)
    out_handle = _handle_spec(source_node, source_handle, "source")
    in_handle = _handle_spec(target_node, target_handle, "target")
    out_type = out_handle.get("dataType")
    in_type = in_handle.get("dataType")
    if out_type and in_type and out_type != in_type:
        raise ValueError(
            f"incompatible handles: {source}.{source_handle} emits {out_type}, "
            f"but {target}.{target_handle} expects {in_type}"
        )


def _extract_graph(strategy_id: int | None, graph_json: dict[str, Any] | None) -> dict[str, Any]:
    """Resolve the working graph from either an inline graph or a saved row."""
    if graph_json is not None:
        graph = copy.deepcopy(graph_json)
        graph.setdefault("schema_version", "1.0.0")
        return graph
    if strategy_id is None:
        raise ValueError("provide strategy_id or graph_json")
    from harness_core.models import SessionLocal

    with SessionLocal() as db:
        return _get_strategy_or_raise(strategy_id, db).graph()


def _record_job(kind: str, payload: dict[str, Any]) -> str:
    """Persist an MCPJob row so long results can be re-read later."""
    from harness_core.models import MCPJob, SessionLocal

    job_id = f"job_{uuid.uuid4().hex[:16]}"
    with SessionLocal() as db:
        db.add(
            MCPJob(
                job_id=job_id,
                user_id=_user_id(),
                kind=kind,
                status="completed",
                result_json=json.dumps(payload, default=str),
                error_json="{}",
            )
        )
        db.commit()
    return job_id


def _stamp_last_backtest(strategy_id: int, payload: dict[str, Any], start_date: str, end_date: str) -> None:
    """Persist a last-backtest summary onto the strategy row (best effort)."""
    from harness_core.models import SessionLocal

    metrics = payload.get("metrics") or {}
    try:
        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            strategy.last_bt_sharpe = metrics.get("sharpe_ratio")
            strategy.last_bt_win_rate = metrics.get("win_rate")
            strategy.last_bt_max_dd = metrics.get("max_drawdown_pct")
            strategy.last_bt_total_return = metrics.get("total_return_pct")
            strategy.last_bt_n_trades = len(payload.get("trades") or [])
            strategy.last_bt_start = start_date[:20]
            strategy.last_bt_end = end_date[:20]
            strategy.last_bt_at = datetime.utcnow()
            db.commit()
    except Exception:  # noqa: BLE001 - summary stamp must never fail the backtest
        pass


def _api_error_payload(exc: api.ApiError) -> dict[str, Any]:
    return {"ok": False, "status_code": exc.status_code, "error": exc.detail}


_GATES = {"all", "lookahead", "sample_size", "costs", "oos_gap", "leverage", "significance"}


# ── registration ─────────────────────────────────────────────────────────────


def register(mcp: FastMCP) -> None:  # noqa: PLR0915 - one tool per statement, intentionally flat
    # ── meta ──────────────────────────────────────────────────────────────

    @mcp.tool()
    async def whoami() -> dict[str, Any]:
        """Describe this MCP server: identity, version, storage paths, and surface size.

        Call once at session start to confirm you are connected to the
        trading-agent harness and to learn where data is persisted.
        """
        from harness_core import __version__
        from harness_core.config import DATA_DIR, DATABASE_URL

        tools = await mcp.list_tools()
        prompts = await mcp.list_prompts()
        return {
            "server": "trading-agent-harness",
            "version": __version__,
            "user_id": _user_id(),
            "surface": {"tools": len(tools), "prompts": len(prompts), "resources": 0},
            "data_dir": str(DATA_DIR),
            "database": DATABASE_URL.split("://", 1)[0],
            "catalog_path": str(catalog_path()),
            "synthetic_data_forced": os.getenv("KVANTS_FORCE_SYNTHETIC", "") in {"1", "true", "yes"},
        }

    # ── catalog + templates ───────────────────────────────────────────────

    @mcp.tool()
    def get_node_catalog(category: str | None = None, compact: bool = True) -> dict[str, Any]:
        """List the node types available for building strategy graphs.

        ``compact=True`` (default) returns one summary row per node — type,
        label, category, tier, and the input/output handle ids — which is
        enough to plan a graph. Use ``describe_node`` for full param specs.
        ``compact=False`` returns complete catalog entries. ``category``
        filters to one of: data, indicator, condition, logic, signal, risk,
        sizing, execution.
        """
        catalog = load_catalog()
        nodes = catalog.get("nodes", [])
        if category:
            nodes = [n for n in nodes if n.get("category") == category]
            if not nodes:
                valid = sorted({n.get("category") for n in catalog.get("nodes", [])})
                raise ValueError(f"unknown category: {category}; valid: {valid}")
        if not compact:
            return {"version": catalog.get("version"), "nodes": nodes, "count": len(nodes)}
        rows = [
            {
                "type": n.get("type"),
                "label": n.get("label"),
                "category": n.get("category"),
                "tier": n.get("tier"),
                "asset_class": n.get("asset_class"),
                "inputs": [h.get("id") for h in n.get("inputs", [])],
                "outputs": [h.get("id") for h in n.get("outputs", [])],
                "n_params": len(n.get("params") or {}),
            }
            for n in nodes
        ]
        return {"version": catalog.get("version"), "nodes": rows, "count": len(rows)}

    @mcp.tool()
    def describe_node(node_type: str) -> dict[str, Any]:
        """Return the full catalog spec for one node type.

        Includes every param (name, type, default, min/max, options) and the
        typed input/output handles you must use in ``wire_nodes``.
        """
        return _catalog_node(node_type)

    @mcp.tool()
    def list_templates() -> dict[str, Any]:
        """List the curated strategy templates that ship with the harness.

        Templates are complete, validated graphs (trend, mean-reversion,
        breakout, carry, …). Fetch one with ``get_template``, or pass its id
        as ``template_id`` to ``create_strategy`` to start from it.
        """
        from harness_core.templates import ALL_TEMPLATES

        rows = [
            {
                "id": t["id"],
                "name": t["name"],
                "description": t["description"],
                "asset": t.get("asset"),
                "timeframe": t.get("timeframe"),
            }
            for t in ALL_TEMPLATES
        ]
        return {"templates": rows, "count": len(rows)}

    @mcp.tool()
    def get_template(template_id: str) -> dict[str, Any]:
        """Fetch a full template payload including its ``graph_json``.

        Use the returned graph directly with ``run_backtest(graph_json=…)``
        or save it via ``create_strategy(template_id=…)``.
        """
        from harness_core.templates import get_template as _get_template_payload

        template = _get_template_payload(template_id)
        if template is None:
            raise ValueError(f"template not found: {template_id}")
        return copy.deepcopy(template)

    # ── strategy CRUD ─────────────────────────────────────────────────────

    @mcp.tool()
    def create_strategy(
        name: str | None = None,
        description: str = "",
        graph_json: dict[str, Any] | None = None,
        meta_json: dict[str, Any] | None = None,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a persisted strategy. Empty graphs are allowed.

        Provide either ``graph_json`` (complete graph), ``template_id``
        (start from a curated template), or neither (empty graph to build up
        with ``add_node`` / ``wire_nodes``). Graphs containing a price-feed
        node are validated on write. Returns the saved strategy including its
        numeric ``id`` — use that id with every other strategy tool.
        """
        from harness_core.models import SessionLocal, Strategy

        if template_id is not None:
            if graph_json is not None:
                raise ValueError("provide graph_json or template_id, not both")
            from harness_core.templates import get_template as _get_template_payload

            template = _get_template_payload(template_id)
            if template is None:
                raise ValueError(f"template not found: {template_id}")
            graph = copy.deepcopy(template["graph_json"])
            name = name or template["name"]
            meta_json = {**(meta_json or {}), "template_id": template_id}
        else:
            graph = copy.deepcopy(graph_json or _empty_graph())
        if not name:
            raise ValueError("name is required (or supply template_id for a default)")
        graph.setdefault("schema_version", "1.0.0")
        _validate_graph_if_meaningful(graph)
        with SessionLocal() as db:
            strategy = Strategy(
                name=name,
                description=description,
                graph_json=json.dumps(graph),
                meta_json=json.dumps(meta_json or {}),
                source="mcp",
                origin="mcp",
            )
            db.add(strategy)
            db.commit()
            db.refresh(strategy)
            return _strategy_to_dict(strategy)

    @mcp.tool()
    def list_strategies(limit: int = 50) -> dict[str, Any]:
        """List saved strategies, most recently updated first.

        Returns summary rows (id, name, node/edge counts, last backtest
        metrics). Fetch full graphs one at a time with ``get_strategy``.
        """
        from harness_core.models import SessionLocal, Strategy

        limit = min(max(limit, 1), 200)
        with SessionLocal() as db:
            rows = (
                db.query(Strategy)
                .order_by(Strategy.updated_at.desc())
                .limit(limit)
                .all()
            )
            return {"strategies": [_strategy_summary(s) for s in rows], "count": len(rows)}

    @mcp.tool()
    def get_strategy(strategy_id: int) -> dict[str, Any]:
        """Fetch one strategy in full: graph, metadata, and last-backtest summary."""
        from harness_core.models import SessionLocal

        with SessionLocal() as db:
            return _strategy_to_dict(_get_strategy_or_raise(strategy_id, db))

    # ── graph mutation ────────────────────────────────────────────────────

    @mcp.tool()
    def set_graph(
        strategy_id: int,
        graph_json: dict[str, Any],
        validate: bool = False,
    ) -> dict[str, Any]:
        """Replace a strategy's entire graph with ``graph_json``.

        The fastest path when you already hold a complete graph (e.g. from
        ``creation_compile_recipe``, ``get_template``, or your own edits).
        ``validate=True`` rejects invalid graphs at write time; the default
        allows saving work-in-progress and validating later via
        ``validate_strategy``.
        """
        from harness_core.models import SessionLocal

        graph = copy.deepcopy(graph_json)
        graph.setdefault("schema_version", "1.0.0")
        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            return _strategy_to_dict(_save_graph(db, strategy, graph, validate=validate))

    @mcp.tool()
    def add_node(
        strategy_id: int,
        node_type: str,
        params: dict[str, Any] | None = None,
        node_id: str | None = None,
        position: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Add one node to a saved strategy's graph.

        ``node_type`` must exist in the catalog (see ``get_node_catalog``).
        Params you omit are filled with catalog defaults. Returns the updated
        strategy; the new node's id is deterministic if you pass ``node_id``,
        otherwise generated as ``<type>_<hex>``.
        """
        from harness_core.models import SessionLocal

        merged_params = {**_default_params(node_type), **(params or {})}
        node = {
            "id": node_id or f"{node_type.replace('-', '_')}_{uuid.uuid4().hex[:8]}",
            "type": node_type,
            "position": position or {"x": 0, "y": 0},
            "data": {"params": merged_params},
        }
        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            graph = strategy.graph()
            if node["id"] in _node_ids(graph):
                raise ValueError(f"duplicate node id: {node['id']}")
            graph.setdefault("nodes", []).append(node)
            result = _strategy_to_dict(_save_graph(db, strategy, graph))
            result["added_node"] = node
            return result

    @mcp.tool()
    def wire_nodes(
        strategy_id: int,
        source: str,
        source_handle: str,
        target: str,
        target_handle: str,
        op: str = "connect",
        edge_id: str | None = None,
    ) -> dict[str, Any]:
        """Connect (or disconnect) two node handles in a saved strategy.

        Handle ids come from the catalog specs (``describe_node`` →
        ``inputs`` / ``outputs``). Connections are type-checked against the
        catalog dataTypes and each input handle accepts at most one edge.
        ``op='disconnect'`` removes the matching edge instead.
        """
        from harness_core.models import SessionLocal

        if op not in {"connect", "disconnect"}:
            raise ValueError("op must be 'connect' or 'disconnect'")
        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            graph = strategy.graph()
            graph.setdefault("edges", [])
            if op == "disconnect":
                graph["edges"] = [
                    e
                    for e in graph["edges"]
                    if not (
                        e.get("source") == source
                        and e.get("sourceHandle") == source_handle
                        and e.get("target") == target
                        and e.get("targetHandle") == target_handle
                    )
                ]
            else:
                _check_edge_compatibility(graph, source, source_handle, target, target_handle)
                for edge in graph["edges"]:
                    if edge.get("target") == target and edge.get("targetHandle") == target_handle:
                        raise ValueError(f"target handle already connected: {target}.{target_handle}")
                graph["edges"].append(
                    {
                        "id": edge_id or f"e_{source}_{source_handle}_{target}_{target_handle}",
                        "source": source,
                        "sourceHandle": source_handle,
                        "target": target,
                        "targetHandle": target_handle,
                    }
                )
            return _strategy_to_dict(_save_graph(db, strategy, graph))

    @mcp.tool()
    def set_node_param(
        strategy_id: int,
        node_id: str,
        params_patch: dict[str, Any],
        replace: bool = False,
    ) -> dict[str, Any]:
        """Patch (default) or replace one node's params in a saved strategy.

        Example: ``set_node_param(3, "rsi_1", {"period": 21})`` changes only
        ``period``; with ``replace=True`` the node's params become exactly
        ``params_patch``.
        """
        from harness_core.models import SessionLocal

        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            graph = strategy.graph()
            node = _node_by_id(graph, node_id)
            data = node.setdefault("data", {})
            if replace:
                data["params"] = dict(params_patch)
            else:
                current = dict(data.get("params") or {})
                current.update(params_patch)
                data["params"] = current
            result = _strategy_to_dict(_save_graph(db, strategy, graph))
            result["updated_node"] = node
            return result

    # ── validation + backtesting ──────────────────────────────────────────

    @mcp.tool()
    def validate_strategy(
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate and compile a strategy graph; returns structured diagnostics.

        Pass either a saved ``strategy_id`` or an inline ``graph_json``.
        Returns ``{ok, errors, warnings, compiled?}`` — fix every error
        before backtesting. Stock-shaped graphs additionally run the
        graph-derived stock gates.
        """
        graph = _extract_graph(strategy_id, graph_json)
        return api.validate_graph_request(graph)

    @mcp.tool()
    def run_backtest(
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        start_date: str = "2024-01-01",
        end_date: str = "2024-12-31",
        initial_capital: float = 10_000.0,
        timeframe_override: str | None = None,
        auto_refine: bool = False,
        fee_rate_maker: float = 0.0002,
        fee_rate_taker: float = 0.00055,
        include_funding: bool = True,
        slippage_bps: float | None = None,
    ) -> dict[str, Any]:
        """Run a single-asset backtest; returns metrics, trades, equity curve, and the validation gate.

        Pass a saved ``strategy_id`` or an inline ``graph_json``. Dates are
        ``YYYY-MM-DD``. ``timeframe_override`` re-times the price feed
        without editing the graph (e.g. "4h"). ``auto_refine=True`` trims
        very long fine-timeframe windows to a sane bar budget (reported in
        ``window_adjustment``). Read ``metrics`` (sharpe_ratio, win_rate,
        max_drawdown_pct, total_return_pct), ``validation_gate``, and — when
        no trades fired — ``zero_trade_diagnosis``. Offline/deterministic
        runs: set env ``KVANTS_FORCE_SYNTHETIC=1``. On failure returns
        ``{ok: false, error}`` with the compiler/engine diagnostic.
        """
        graph = _extract_graph(strategy_id, graph_json)
        try:
            payload = api.run_backtest(
                api.BacktestRequest(
                    graph_json=graph,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    fee_rate_maker=fee_rate_maker,
                    fee_rate_taker=fee_rate_taker,
                    include_funding=include_funding,
                    slippage_bps=slippage_bps,
                    timeframe_override=timeframe_override,
                    auto_refine=auto_refine,
                    strategy_id=strategy_id,
                )
            )
        except api.ApiError as exc:
            return _api_error_payload(exc)
        payload["job_id"] = _record_job("backtest_single", payload)
        if strategy_id is not None and payload.get("status") == "ok":
            _stamp_last_backtest(strategy_id, payload, start_date, end_date)
        return payload

    @mcp.tool()
    def run_backtest_multi_asset(
        assets: list[str],
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        exchange: str | None = None,
        start_date: str = "2024-01-01",
        end_date: str = "2024-12-31",
        initial_capital: float = 10_000.0,
        timeframe_override: str | None = None,
        universe_snapshot: str | None = None,
    ) -> dict[str, Any]:
        """Backtest the same graph across up to 60 assets and compare results.

        Each asset is a full backtest run (cost scales linearly). ``assets``
        are venue symbols like "BTC/USDT:USDT". ``universe_snapshot`` (a
        frozen snapshot name under the data dir) overrides ``assets`` to
        avoid survivorship bias. Returns one result row per asset plus an
        aggregate summary.
        """
        graph = _extract_graph(strategy_id, graph_json)
        try:
            payload = api.backtest_multi_asset(
                api.MultiAssetRequest(
                    graph_json=graph,
                    assets=assets,
                    exchange=exchange,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    timeframe_override=timeframe_override,
                    universe_snapshot=universe_snapshot,
                )
            )
        except api.ApiError as exc:
            return _api_error_payload(exc)
        payload["job_id"] = _record_job("backtest_multi_asset", payload)
        return payload

    @mcp.tool()
    def run_backtest_sweep(
        timeframes: list[str],
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        start_date: str = "2024-01-01",
        end_date: str = "2024-12-31",
        initial_capital: float = 10_000.0,
    ) -> dict[str, Any]:
        """Backtest the same graph at multiple timeframes (max 8) and compare.

        Answers "is my signal stronger at 5m or 1h?". Each timeframe is a
        full backtest. Returns a result-per-timeframe table.
        """
        graph = _extract_graph(strategy_id, graph_json)
        try:
            payload = api.backtest_sweep(
                api.SweepRequest(
                    graph_json=graph,
                    timeframes=timeframes,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                )
            )
        except api.ApiError as exc:
            return _api_error_payload(exc)
        payload["job_id"] = _record_job("backtest_sweep", payload)
        return payload

    @mcp.tool()
    def run_walk_forward(
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        start_date: str = "2024-01-01",
        end_date: str = "2024-12-31",
        initial_capital: float = 10_000.0,
        n_segments: int = 5,
    ) -> dict[str, Any]:
        """Run anchored walk-forward analysis (in-sample vs out-of-sample).

        Splits the window into ``n_segments`` (2–20) and reports per-segment
        and aggregate in-sample/out-of-sample metrics plus walk-forward
        efficiency. Pass the returned report dict to ``run_gates`` as
        ``walk_forward_report`` — most gates require it. A strategy that
        only performs in-sample is overfit; do not trust a backtest that
        hasn't passed this.
        """
        graph = _extract_graph(strategy_id, graph_json)
        try:
            payload = api.walk_forward(
                api.WalkForwardRequest(
                    graph_json=graph,
                    start_date=start_date,
                    end_date=end_date,
                    initial_capital=initial_capital,
                    n_segments=n_segments,
                )
            )
        except api.ApiError as exc:
            return _api_error_payload(exc)
        payload["job_id"] = _record_job("walk_forward", payload)
        return payload

    @mcp.tool()
    def run_gates(
        gate: str = "all",
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        walk_forward_report: dict[str, Any] | None = None,
        min_trades: int = 20,
        cost_per_trade_bps: float = 10.0,
        min_ratio: float = 3.0,
        max_sharpe_gap: float = 0.5,
        cap: float = 100.0,
        min_t_stat: float = 2.0,
    ) -> dict[str, Any]:
        """Run research-quality gates over a graph and/or walk-forward report.

        ``gate`` is one of: all, lookahead, sample_size, costs, oos_gap,
        leverage, significance. ``lookahead`` needs only the graph
        (strategy_id or graph_json); every other gate needs
        ``walk_forward_report`` (the dict returned by ``run_walk_forward``);
        ``leverage`` and ``all`` need both. ``all`` returns every gate plus a
        markdown report. Treat a failing gate as a hard stop: fix the
        strategy, don't rationalize the failure.
        """
        if gate not in _GATES:
            raise ValueError(f"unknown gate: {gate}; valid: {sorted(_GATES)}")
        graph: dict[str, Any] | None = None
        if strategy_id is not None or graph_json is not None:
            graph = _extract_graph(strategy_id, graph_json)
        try:
            if gate == "lookahead":
                if graph is None:
                    raise ValueError("lookahead gate requires strategy_id or graph_json")
                return api.gate_lookahead(api.GateLookaheadRequest(graph=graph))
            req = api.GateOnReportRequest(
                graph=graph,
                wfr=walk_forward_report,
                strategy_id=str(strategy_id) if strategy_id is not None else "ad-hoc",
                min_trades=min_trades,
                cost_per_trade_bps=cost_per_trade_bps,
                min_ratio=min_ratio,
                max_sharpe_gap=max_sharpe_gap,
                cap=cap,
                min_t_stat=min_t_stat,
            )
            fn = {
                "all": api.gate_all,
                "sample_size": api.gate_sample_size,
                "costs": api.gate_costs,
                "oos_gap": api.gate_oos_gap,
                "leverage": api.gate_leverage,
                "significance": api.gate_significance,
            }[gate]
            return fn(req)
        except api.ApiError as exc:
            return _api_error_payload(exc)

    @mcp.tool()
    def cost_model(
        venue: str,
        asset: str,
        notional_usd: float,
        side: str = "long",
        hours_held: float = 1.0,
        funding_rate_per_window: float = 0.0001,
    ) -> dict[str, Any]:
        """Estimate the all-in round-trip cost of one trade before you run it.

        Breaks a hypothetical position (venue, asset, notional, direction,
        holding time) into taker fees, slippage, funding, and market impact
        — total and per-unit bps. If expected edge per trade is below
        ``per_unit_bps``, the strategy loses money after costs.
        """
        try:
            return api.cost_model(
                api.CostModelRequest(
                    venue=venue,
                    asset=asset,
                    notional_usd=notional_usd,
                    side=side,  # type: ignore[arg-type]
                    hours_held=hours_held,
                    funding_rate_per_window=funding_rate_per_window,
                )
            )
        except api.ApiError as exc:
            return _api_error_payload(exc)

    # ── export / import ───────────────────────────────────────────────────

    @mcp.tool()
    def export_strategy_json(strategy_id: int) -> dict[str, Any]:
        """Export a saved strategy as a portable ``.kvants.json`` payload.

        The payload round-trips: save it to a file and re-create the strategy
        anywhere via ``create_strategy(graph_json=payload["graph_json"])``.
        """
        from harness_core.models import SessionLocal

        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            return {
                "kvants_export_version": "1.0",
                "name": strategy.name,
                "description": strategy.description or "",
                "graph_json": strategy.graph(),
                "meta_json": strategy.meta(),
            }

    @mcp.tool()
    def export_pine(
        strategy_id: int | None = None,
        graph_json: dict[str, Any] | None = None,
        strategy_name: str | None = None,
    ) -> dict[str, Any]:
        """Transpile a strategy graph to TradingView Pine Script v6.

        Pass a saved ``strategy_id`` or an inline ``graph_json``. Returns
        ``{pine_script, warnings, unsupported_nodes}`` — check
        ``unsupported_nodes``: those parts of the graph are NOT represented
        in the Pine output. On failure returns ``{ok: false, error}``.
        """
        from harness_core.compiler.compiler import compile_graph
        from harness_core.compiler.validator import ValidationError
        from harness_core.exporters.pine_script import PineTranspileError, transpile_to_pine

        name = strategy_name
        if graph_json is None and strategy_id is not None and name is None:
            from harness_core.models import SessionLocal

            with SessionLocal() as db:
                name = _get_strategy_or_raise(strategy_id, db).name
        graph = _extract_graph(strategy_id, graph_json)
        try:
            compiled = compile_graph(graph, strategy_id=str(strategy_id or "export"))
            export = transpile_to_pine(compiled, strategy_name=name or "Harness Strategy")
            return {
                "ok": True,
                "pine_script": export.pine_script,
                "warnings": export.warnings,
                "unsupported_nodes": export.unsupported_nodes,
            }
        except ValidationError as exc:
            return {"ok": False, "error": exc.to_dict()}
        except PineTranspileError as exc:
            return {"ok": False, "error": {"code": "TRANSPILE_ERROR", "message": str(exc)}}

    @mcp.tool()
    def import_pine(
        pine_script: str,
        name: str = "Imported Pine Strategy",
        description: str = "",
        asset: str = "BTC/USDT:USDT",
        timeframe: str | None = None,
        exchange: str = "okx",
        save: bool = True,
    ) -> dict[str, Any]:
        """Convert a TradingView Pine (v6) script into a strategy graph.

        Maps Pine indicators/conditions/orders onto catalog nodes; constructs
        that have no standard node become pine-custom nodes executed by the
        built-in Pine interpreter. ``timeframe=None`` infers the timeframe
        from script hints. ``save=True`` (default) persists the result as a
        new strategy; otherwise only the graph and import summary are
        returned. On parse failure returns ``{ok: false, error}`` with
        line/column info. Check ``summary.reasons`` and ``summary.rejected``
        for anything the importer could not map.
        """
        # Populate the mapping-rule registry and the Pine-interpreter
        # builtins (idempotent module imports) before running the importer.
        import harness_core.engine.pine_interp.builtins.math  # noqa: F401
        import harness_core.engine.pine_interp.builtins.pine  # noqa: F401
        import harness_core.engine.pine_interp.builtins.ta  # noqa: F401
        import harness_core.pine_importer.rules.conditions  # noqa: F401
        import harness_core.pine_importer.rules.indicators  # noqa: F401
        import harness_core.pine_importer.rules.inputs  # noqa: F401
        import harness_core.pine_importer.rules.mtf  # noqa: F401
        import harness_core.pine_importer.rules.signals  # noqa: F401
        from harness_core.compiler.validator import ValidationError
        from harness_core.pine_importer.mapper import import_pine_to_graph
        from harness_core.pine_parser.errors import ParseError

        try:
            graph, summary = import_pine_to_graph(
                pine_script, asset=asset, timeframe=timeframe, exchange=exchange
            )
        except ParseError as exc:
            return {
                "ok": False,
                "error": {
                    "kind": "parse_error",
                    "line": exc.line,
                    "col": exc.col,
                    "message": str(exc),
                },
            }
        except ValidationError as exc:
            return {"ok": False, "error": {"kind": "validation_error", **exc.to_dict()}}
        except ValueError as exc:
            return {"ok": False, "error": {"kind": "parse_error", "message": str(exc)}}

        result: dict[str, Any] = {"ok": True, "graph_json": graph, "summary": summary.to_dict()}
        if save:
            from harness_core.models import SessionLocal, Strategy

            meta = {
                "imported_from": "pine_mcp",
                "import_summary": {
                    "n_standard": summary.n_standard,
                    "n_custom": summary.n_custom,
                    "reasons": summary.reasons,
                },
                "pine_strategy_props": summary.strategy_props,
            }
            with SessionLocal() as db:
                strategy = Strategy(
                    name=name,
                    description=description,
                    graph_json=json.dumps(graph),
                    meta_json=json.dumps(meta),
                    source="mcp",
                    origin="pine_import",
                )
                db.add(strategy)
                db.commit()
                db.refresh(strategy)
                result["strategy"] = {"id": strategy.id, "name": strategy.name}
        return result

    # ── strategy brain ────────────────────────────────────────────────────

    @mcp.tool()
    def get_brain(
        strategy_id: int,
        sections: list[str] | None = None,
        events_limit: int = 20,
    ) -> dict[str, Any]:
        """Read a strategy's brain: markdown memory, event log, and analytics.

        The brain is the strategy's persistent memory across sessions — read
        it BEFORE modifying a strategy you didn't just create. ``sections``
        selects structured analytic sections from the on-disk brain (e.g.
        identity, calibration, edge; missing sections come back as
        ``{available: false}``). ``events_limit`` caps the recent
        BrainEvent rows returned.
        """
        from harness_core.brain.brain import get_or_seed_brain, list_brain_events
        from harness_core.brain.layers import get_brain_json
        from harness_core.models import SessionLocal

        with SessionLocal() as db:
            strategy = _get_strategy_or_raise(strategy_id, db)
            brain_md = get_or_seed_brain(db, strategy_id)
            events = list_brain_events(db, strategy_id, limit=min(max(events_limit, 1), 200))
            payload: dict[str, Any] = {
                "strategy_id": strategy_id,
                "strategy_name": strategy.name,
                "brain_md": brain_md,
                "brain_version": strategy.brain_version,
                "events": events,
            }
        if sections:
            brain_json = get_brain_json(strategy_id)
            payload["sections"] = {
                nm: brain_json.get(nm, {"available": False}) for nm in sections
            }
        return payload

    @mcp.tool()
    def append_brain_note(strategy_id: int, heading: str, body: str) -> dict[str, Any]:
        """Append a timestamped markdown note to a strategy's brain.

        Use after every meaningful experiment: what you changed, what the
        backtest/gates said, and what to try next. This is how learnings
        survive across sessions. Returns the full updated ``brain_md``.
        """
        from harness_core.brain.brain import append_brain_section
        from harness_core.models import SessionLocal

        with SessionLocal() as db:
            _get_strategy_or_raise(strategy_id, db)
            text = append_brain_section(db, strategy_id, heading=heading, body=body)
            return {"strategy_id": strategy_id, "brain_md": text}

    # ── creation gym ──────────────────────────────────────────────────────

    @mcp.tool()
    def creation_affordances() -> dict[str, Any]:
        """Return the creation-gym affordance map: what you can build, compactly.

        Lists recipe archetypes, tunable dimensions, and node building blocks
        in a form optimized for planning. Read this before authoring recipes
        for ``creation_compile_recipe``.
        """
        return api.build_affordance_map()

    @mcp.tool()
    def creation_compile_recipe(recipe: dict[str, Any]) -> dict[str, Any]:
        """Compile a compact strategy recipe into a full node graph.

        A recipe declares intent (archetype, entry/exit logic, risk, sizing)
        instead of raw nodes/edges — see ``creation_affordances`` for the
        accepted shape. Returns the compiled graph plus diagnostics; feed the
        graph to ``validate_strategy`` / ``run_backtest`` or persist it with
        ``create_strategy`` / ``set_graph``.
        """
        return api.compile_recipe(recipe)

    @mcp.tool()
    def creation_score(metrics: dict[str, Any]) -> dict[str, Any]:
        """Score a backtest metrics dict into a single comparable quality number.

        Pass the ``metrics`` object returned by ``run_backtest``. Returns the
        composite score with per-component breakdown — use it to rank
        candidate strategies inside an iteration loop.
        """
        return api.score_candidate(metrics)

    @mcp.tool()
    def creation_benchmark() -> dict[str, Any]:
        """Run the built-in creation benchmark suite (slow: many backtests).

        Compiles and backtests the reference recipe set, returning scores per
        candidate — a sanity baseline for the full recipe → graph → backtest
        → score pipeline on this installation.
        """
        return api.run_creation_benchmark()
