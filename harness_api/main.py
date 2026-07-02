"""Thin FastAPI service over :mod:`harness_core.api`.

Every compute endpoint is a one-line delegation to the transport-neutral
functions in ``harness_core.api`` (which already carry the request pydantic
models ported from the product routers). This module adds only:

- HTTP routing + the ``ApiError`` → ``HTTPException``-shaped JSON mapping.
- Strategy CRUD persistence against ``harness_core.models.Strategy``.
- Pine import/export orchestration (parse errors → structured 400 payloads,
  ported from the product ``import_pine`` / ``export`` routers).
- Optional single-token bearer auth: when ``HARNESS_API_TOKEN`` is set every
  ``/api/*`` request must send ``Authorization: Bearer <token>``. ``/health``
  stays open for container probes.

Heavy imports (engine / nautilus / pine importer / SQLAlchemy models) stay
lazy inside handlers, mirroring harness_core.api's own style.
"""
from __future__ import annotations

import hmac
import json
import os
import re
from typing import Any, Iterator

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from harness_core import __version__
from harness_core import api as core
from harness_core.api import ApiError

# ── Auth (optional single bearer token) ──────────────────────────────────────


def require_bearer_token(authorization: str | None = Header(default=None)) -> None:
    """403-free single-token gate. No ``HARNESS_API_TOKEN`` in the env = open.

    The token is read per-request (not at import) so tests and process
    managers can set/rotate it without restarting the interpreter.
    """
    token = (os.getenv("HARNESS_API_TOKEN") or "").strip()
    if not token:
        return
    supplied = ""
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not hmac.compare_digest(supplied, token):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid bearer token. Send 'Authorization: Bearer <HARNESS_API_TOKEN>'.",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ── App + error mapping ──────────────────────────────────────────────────────

app = FastAPI(
    title="trading-agent-harness API",
    version=__version__,
    description="HTTP surface over harness_core.api: validate, backtest, gate, "
    "score and iterate node-graph trading strategies.",
)

api = APIRouter(prefix="/api", dependencies=[Depends(require_bearer_token)])


@app.exception_handler(ApiError)
def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    """harness_core.api raises ApiError (status_code + detail) — the shape of
    fastapi.HTTPException without the dependency. Map it straight back."""
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "trading-agent-harness", "version": __version__}


# ── DB session dependency ────────────────────────────────────────────────────


def get_db() -> Iterator[Any]:
    from harness_core.models import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ── Catalog ──────────────────────────────────────────────────────────────────


@api.get("/catalog")
def get_catalog() -> dict[str, Any]:
    """The full node catalog (same JSON that ships in harness_core/catalog/data)."""
    from harness_core.catalog import load_catalog

    return load_catalog()


@api.get("/catalog/{node_type}")
def get_catalog_node(node_type: str) -> dict[str, Any]:
    """Spec for a single node type (params, inputs, outputs)."""
    from harness_core.catalog import get_node_spec

    spec = get_node_spec(node_type)
    if spec is None:
        raise HTTPException(status_code=404, detail=f"unknown node type: {node_type}")
    return spec


# ── Templates ────────────────────────────────────────────────────────────────


@api.get("/templates")
def list_templates() -> list[dict[str, Any]]:
    from harness_core.templates import ALL_TEMPLATES

    return [
        {
            "id": t["id"],
            "name": t["name"],
            "description": t.get("description", ""),
            "asset": t.get("asset", ""),
            "timeframe": t.get("timeframe", ""),
        }
        for t in ALL_TEMPLATES
    ]


@api.get("/templates/{template_id}")
def get_template(template_id: str) -> dict[str, Any]:
    """Full template including graph_json — clone it into a new strategy."""
    from harness_core.templates import get_template as _get_template

    t = _get_template(template_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return t


# ── Strategies CRUD (harness_core.models.Strategy) ───────────────────────────


class StrategyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    graph_json: dict[str, Any]
    meta_json: dict[str, Any] = Field(default_factory=dict)


class StrategyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    graph_json: dict[str, Any] | None = None
    meta_json: dict[str, Any] | None = None


def _strategy_iso(dt: Any) -> str:
    """ISO 8601 with explicit `Z` UTC marker (ported from the product router)."""
    if dt is None:
        return ""
    if getattr(dt, "tzinfo", None) is not None:
        from datetime import timezone

        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat() + "Z"


def _strategy_out(s: Any) -> dict[str, Any]:
    return {
        "id": s.id,
        "name": s.name,
        "description": s.description or "",
        "graph_json": json.loads(s.graph_json or "{}"),
        "meta_json": json.loads(s.meta_json or "{}"),
        "source": s.source,
        "created_at": _strategy_iso(s.created_at),
        "updated_at": _strategy_iso(s.updated_at),
    }


def _get_strategy_or_404(strategy_id: int, db: Any) -> Any:
    from harness_core.models import Strategy

    s = db.get(Strategy, strategy_id)
    if s is None:
        raise HTTPException(status_code=404, detail=f"strategy {strategy_id} not found")
    return s


@api.post("/strategies", status_code=201)
def create_strategy(req: StrategyCreate, db: Any = Depends(get_db)) -> dict[str, Any]:
    from harness_core.models import Strategy

    s = Strategy(
        name=req.name,
        description=req.description or "",
        graph_json=json.dumps(req.graph_json),
        meta_json=json.dumps(req.meta_json or {}),
        source="api",
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return _strategy_out(s)


@api.get("/strategies")
def list_strategies(db: Any = Depends(get_db)) -> list[dict[str, Any]]:
    from harness_core.models import Strategy

    rows = db.query(Strategy).order_by(Strategy.updated_at.desc()).all()
    return [_strategy_out(s) for s in rows]


@api.get("/strategies/{strategy_id}")
def get_strategy(strategy_id: int, db: Any = Depends(get_db)) -> dict[str, Any]:
    return _strategy_out(_get_strategy_or_404(strategy_id, db))


@api.put("/strategies/{strategy_id}")
def update_strategy(strategy_id: int, req: StrategyUpdate, db: Any = Depends(get_db)) -> dict[str, Any]:
    s = _get_strategy_or_404(strategy_id, db)
    if req.name is not None:
        s.name = req.name
    if req.description is not None:
        s.description = req.description
    if req.graph_json is not None:
        s.graph_json = json.dumps(req.graph_json)
    if req.meta_json is not None:
        s.meta_json = json.dumps(req.meta_json)
    db.commit()
    db.refresh(s)
    return _strategy_out(s)


@api.delete("/strategies/{strategy_id}", status_code=204)
def delete_strategy(strategy_id: int, db: Any = Depends(get_db)) -> None:
    s = _get_strategy_or_404(strategy_id, db)
    db.delete(s)
    db.commit()


# ── Validation ───────────────────────────────────────────────────────────────


@api.post("/validate")
def validate(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Validate + compile a graph. Accepts ``{"graph_json": {...}}`` or a raw
    graph object (anything carrying a ``nodes`` key)."""
    graph = body.get("graph_json") if isinstance(body.get("graph_json"), dict) else body
    return core.validate_graph_request(graph)


# ── Backtests ────────────────────────────────────────────────────────────────


@api.post("/backtest")
def backtest(req: core.BacktestRequest) -> dict[str, Any]:
    return core.run_backtest(req)


@api.post("/backtest/multi")
def backtest_multi(req: core.MultiAssetRequest) -> dict[str, Any]:
    return core.backtest_multi_asset(req)


@api.post("/backtest/sweep")
def backtest_sweep(req: core.SweepRequest) -> dict[str, Any]:
    return core.backtest_sweep(req)


@api.post("/walkforward")
def walkforward(req: core.WalkForwardRequest) -> dict[str, Any]:
    return core.walk_forward(req)


# ── Gates + cost model ───────────────────────────────────────────────────────


@api.post("/gates/lookahead")
def gates_lookahead(req: core.GateLookaheadRequest) -> dict[str, Any]:
    return core.gate_lookahead(req)


@api.post("/gates/sample-size")
def gates_sample_size(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_sample_size(req)


@api.post("/gates/costs")
def gates_costs(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_costs(req)


@api.post("/gates/oos-gap")
def gates_oos_gap(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_oos_gap(req)


@api.post("/gates/leverage")
def gates_leverage(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_leverage(req)


@api.post("/gates/significance")
def gates_significance(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_significance(req)


@api.post("/gates/all")
def gates_all(req: core.GateOnReportRequest) -> dict[str, Any]:
    return core.gate_all(req)


@api.post("/cost-model")
def cost_model(req: core.CostModelRequest) -> dict[str, Any]:
    return core.cost_model(req)


# ── Creation gym ─────────────────────────────────────────────────────────────


@api.get("/creation/affordances")
def creation_affordances() -> dict[str, Any]:
    return core.build_affordance_map()


@api.post("/creation/compile-recipe")
def creation_compile_recipe(recipe: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Compile a compact recipe (``{"family": ..., ...}``) into graph JSON."""
    try:
        return core.compile_recipe(recipe)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "RECIPE_INVALID", "message": str(exc)}) from exc


@api.post("/creation/score")
def creation_score(metrics: dict[str, Any] = Body(...)) -> dict[str, Any]:
    return core.score_candidate(metrics)


@api.get("/creation/benchmark")
def creation_benchmark() -> dict[str, Any]:
    return core.run_creation_benchmark()


# ── Pine import / export ─────────────────────────────────────────────────────


class ImportPineRequest(BaseModel):
    pine_script: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None


_LEXER_LOCATION_RE = re.compile(r" at (?P<line>\d+):(?P<col>\d+)$")


def _lexer_error_detail(exc: ValueError) -> dict[str, Any] | None:
    """Structured detail for pine-lexer ValueErrors (ported from the product
    import router)."""
    message = str(exc)
    if not (
        message.startswith("unexpected char ")
        or message.startswith("invalid color literal ")
        or message.startswith("unterminated string ")
    ):
        return None
    detail: dict[str, Any] = {
        "kind": "parse_error",
        "message": message,
    }
    match = _LEXER_LOCATION_RE.search(message)
    if match:
        detail["line"] = int(match.group("line"))
        detail["col"] = int(match.group("col"))
    return detail


@api.post("/import/pine")
def import_pine(req: ImportPineRequest, db: Any = Depends(get_db)) -> dict[str, Any]:
    """Pine Script v6 → graph. Persists a Strategy row and returns
    ``{"strategy": {...}, "summary": {...}, "graph_json": {...}}``."""
    # Register mapping-rule modules + Pine-interpreter builtins so the
    # registries are populated for this request (idempotent module imports;
    # same list the product import router registers at startup).
    import harness_core.pine_importer.rules.indicators  # noqa: F401
    import harness_core.pine_importer.rules.conditions  # noqa: F401
    import harness_core.pine_importer.rules.signals  # noqa: F401
    import harness_core.pine_importer.rules.inputs  # noqa: F401
    import harness_core.pine_importer.rules.mtf  # noqa: F401
    import harness_core.engine.pine_interp.builtins.ta  # noqa: F401
    import harness_core.engine.pine_interp.builtins.math  # noqa: F401
    import harness_core.engine.pine_interp.builtins.pine  # noqa: F401

    from harness_core.compiler.validator import ValidationError
    from harness_core.pine_importer.mapper import import_pine_to_graph
    from harness_core.pine_parser.errors import ParseError

    try:
        graph, summary = import_pine_to_graph(req.pine_script)
    except ParseError as e:
        raise HTTPException(
            status_code=400,
            detail={"kind": "parse_error", "line": e.line, "col": e.col, "message": str(e)},
        ) from e
    except ValidationError as e:
        raise HTTPException(
            status_code=400,
            detail={
                "kind": "validation_error",
                "code": e.code,
                "message": e.message,
                "node_ids": e.node_ids,
                "edge_ids": e.edge_ids,
            },
        ) from e
    except ValueError as e:
        detail = _lexer_error_detail(e)
        if detail is None:
            raise
        raise HTTPException(status_code=400, detail=detail) from e

    from harness_core.models import Strategy

    meta = {
        "imported_from": "pine_paste",
        "import_summary": {
            "n_standard": summary.n_standard,
            "n_custom": summary.n_custom,
            "reasons": summary.reasons,
        },
        # Pine ``strategy(...)`` kwargs that don't live in any graph node but
        # materially shape the backtest (capital / commission / fill mode).
        "pine_strategy_props": summary.strategy_props,
    }
    strat = Strategy(
        name=req.name,
        description=req.description or "",
        graph_json=json.dumps(graph),
        meta_json=json.dumps(meta),
        source="api",
    )
    db.add(strat)
    db.commit()
    db.refresh(strat)

    return {
        "strategy": {"id": strat.id, "name": strat.name},
        "summary": summary.to_dict(),
        "graph_json": graph,
    }


def _safe_filename(name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return safe.strip("_") or "harness_strategy"


@api.get("/export/pine/{strategy_id}")
def export_pine(strategy_id: int, db: Any = Depends(get_db)) -> dict[str, Any]:
    """Graph → Pine Script v6 (deterministic transpile; the product's
    lint/AI-repair pipeline is not part of the standalone harness)."""
    s = _get_strategy_or_404(strategy_id, db)

    from harness_core.compiler.validator import ValidationError

    try:
        compiled = core.compile_graph(json.loads(s.graph_json or "{}"), strategy_id=str(s.id))
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=e.to_dict()) from e

    from harness_core.exporters.pine_script import PineTranspileError, transpile_to_pine

    try:
        export = transpile_to_pine(compiled, strategy_name=s.name)
    except PineTranspileError as e:
        raise HTTPException(status_code=400, detail={"code": "TRANSPILE_ERROR", "message": str(e)}) from e

    return {
        "strategy_id": s.id,
        "filename": _safe_filename(s.name) + ".pine",
        "pine_script": export.pine_script,
        "warnings": export.warnings,
        "unsupported_nodes": export.unsupported_nodes,
    }


app.include_router(api)
