#!/usr/bin/env python3
"""harness — agent-facing CLI for the standalone trading agent harness.

Reworked from the legacy Kvants agent CLI (``kvants_cli.py``). The verb
surface, JSON-to-stdout output, and exit-code contract are preserved; every
HTTP call to the product backend has been replaced with a direct in-process
call into ``harness_core.api``. Set ``--backend-url`` (or
``HARNESS_BACKEND_URL`` / ``KVANTS_BACKEND_URL``) to route the core verbs
(validate / backtest / gates / cost-model / catalog / templates / creation)
through a running ``harness-api`` service instead; all other verbs always run
in-process.

Workspace: commands that operate on "the current graph" resolve a workspace
directory (``HARNESS_WORKSPACE`` / ``KVANTS_WORKSPACE`` env, else the cwd)
and read ``current_graph.json`` inside it. Every graph verb also accepts
``--graph PATH`` so no workspace is required.

Commands (new-style + legacy aliases):
    catalog list|show               (aliases: list-nodes, describe-node)
    templates list|get
    graph validate [PATH]           (alias: validate)
    summary / diff / node-set       local graph inspection + editing
    backtest run [PATH] --start --end [--timeframe]   (alias: quick-backtest [--days])
    walkforward run [PATH]          (alias: walk-forward) — rolling OOS report
    significance-test               stats on the latest backtest returns
    cost-model                      round-trip venue cost estimate
    gate all|<name>                 pre-promotion gates (reads walk-forward report)
    mine <subcommand>               statistics mining on caller-supplied arrays
    market-state / events / factor-decompose / universe-pit
    learning-report / learning-snapshot / learning-reoptimize
    brain show|read|append|milestone|facts|graph|layers
    creation affordances|compile-recipe|score|benchmark  (alias: recipe compile)
    import-pine <file.pine> / export-pine [PATH]

Exit codes:
    0  success / valid / gate passed
    1  validation error / not found / gate failed
    2  bad arguments / missing input data
    3  backend unreachable (only in --backend-url mode)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

FORECAST_HYPOTHESIS_GUIDANCE = (
    "Forecast nodes are hypotheses unless backed by backtest or live evidence."
)

LATEST_BACKTEST_FILENAMES = ("latest_backtest.json", "LATEST_BACKTEST.json")
LATEST_WALK_FORWARD_FILENAME = "LATEST_WALK_FORWARD.json"


def _resolve_workspace() -> Path:
    """Resolve the workspace directory.

    Priority:
      1. ``HARNESS_WORKSPACE`` (or legacy ``KVANTS_WORKSPACE``) env var if it
         points to an existing directory.
      2. ``Path.cwd()`` — run the CLI from any per-strategy workspace dir.
    """
    for var in ("HARNESS_WORKSPACE", "KVANTS_WORKSPACE"):
        env_path = os.getenv(var)
        if env_path:
            p = Path(env_path)
            if p.exists():
                return p
    return Path.cwd()


WORKSPACE = _resolve_workspace()
GRAPH_PATH = WORKSPACE / "current_graph.json"
CATALOG_PATH = WORKSPACE / "node_catalog.json"
INIT_PATH = WORKSPACE / ".workspace_init.json"
BRAIN_FILE = WORKSPACE / "BRAIN.md"


# ---------------------------------------------------------------------------
# Small shared helpers (no harness_core imports here — keep `--help` <1s)
# ---------------------------------------------------------------------------


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _graph_file(args: argparse.Namespace) -> Path:
    """Resolve the graph file for a graph verb: positional > --graph > workspace."""
    pos = getattr(args, "graph_path", None)
    opt = getattr(args, "graph", None)
    if pos:
        return Path(pos)
    if opt:
        return Path(opt)
    return GRAPH_PATH


def _load_graph(args: argparse.Namespace) -> dict[str, Any]:
    path = _graph_file(args)
    if not path.exists():
        print(f"error: {path} not found (pass --graph PATH or run from a workspace)", file=sys.stderr)
        sys.exit(1)
    return json.loads(path.read_text())


def _load_catalog() -> dict[str, Any]:
    """Workspace node_catalog.json when present (legacy layout), else the packaged catalog."""
    if CATALOG_PATH.exists():
        return json.loads(CATALOG_PATH.read_text())
    from harness_core.catalog import load_catalog

    return load_catalog()


def _strategy_id_or_none(args: argparse.Namespace) -> int | None:
    sid = getattr(args, "strategy_id", None)
    if sid is not None:
        return sid
    for var in ("HARNESS_STRATEGY_ID", "KVANTS_STRATEGY_ID"):
        env = os.getenv(var)
        if env:
            try:
                return int(env)
            except ValueError:
                return None
    return None


def _require_strategy_id(args: argparse.Namespace) -> int:
    sid = _strategy_id_or_none(args)
    if sid is None:
        print(
            "error: --strategy-id required or set HARNESS_STRATEGY_ID "
            "(legacy KVANTS_STRATEGY_ID) env var",
            file=sys.stderr,
        )
        sys.exit(2)
    return sid


def _db_session() -> Any:
    from harness_core.models import SessionLocal

    return SessionLocal()


def _save_workspace_file(filename: str, payload: Any) -> None:
    """Best-effort persistence of run artifacts into the workspace."""
    try:
        if WORKSPACE.is_dir():
            (WORKSPACE / filename).write_text(
                json.dumps(payload, indent=2, default=str), encoding="utf-8"
            )
    except OSError:
        pass


def _write_out(path_str: str | None, payload: Any) -> None:
    if path_str:
        Path(path_str).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def _returns_from_equity(curve: list[Any]) -> list[float]:
    eq = [
        float(p["equity"])
        for p in curve
        if isinstance(p, dict) and p.get("equity") is not None
    ]
    return [eq[i] / eq[i - 1] - 1.0 for i in range(1, len(eq)) if eq[i - 1]]


def _is_api_error(exc: Exception) -> bool:
    return hasattr(exc, "status_code") and hasattr(exc, "detail")


# ---------------------------------------------------------------------------
# Optional HTTP override (people running harness-api). Default is in-process.
# ---------------------------------------------------------------------------


def _backend_url(args: argparse.Namespace) -> str | None:
    return (
        getattr(args, "backend_url", None)
        or os.getenv("HARNESS_BACKEND_URL")
        or os.getenv("KVANTS_BACKEND_URL")
        or None
    )


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    token = (
        os.getenv("HARNESS_API_TOKEN")
        or os.getenv("KVANTS_API_TOKEN")
        or os.getenv("KVANTS_AUTH_TOKEN")
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http(base: str, path: str, body: dict | None = None, timeout: int = 300) -> tuple[int, Any]:
    """GET (body=None) or POST JSON. Returns (exit_code, data)."""
    import urllib.error
    import urllib.request

    url = f"{base.rstrip('/')}{path}"
    if body is None:
        req = urllib.request.Request(url, headers=_auth_headers())
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode(),
            headers=_auth_headers({"Content-Type": "application/json"}),
        )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 0, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            print(
                "error: authentication required. Set HARNESS_API_TOKEN to a valid bearer token.",
                file=sys.stderr,
            )
            return 1, {}
        raw = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(raw)
        except Exception:  # noqa: BLE001
            detail = {"error": raw}
        return 1, detail
    except Exception as e:  # noqa: BLE001 — URLError, timeout, refused …
        print(f"error: backend unreachable: {e}", file=sys.stderr)
        return 3, {}


# ---------------------------------------------------------------------------
# Catalog + templates
# ---------------------------------------------------------------------------


def cmd_catalog_list(args: argparse.Namespace) -> int:
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/catalog")
        if code:
            return code
        catalog = data if isinstance(data, dict) and "nodes" in data else {"nodes": data}
    else:
        catalog = _load_catalog()
    nodes = catalog.get("nodes", [])
    if args.category:
        nodes = [n for n in nodes if n.get("category") == args.category]
    rows = [{
        "type": n["type"],
        "category": n.get("category"),
        "label": n.get("label"),
        "tier": n.get("tier"),
        "n_inputs": len(n.get("inputs", [])),
        "n_outputs": len(n.get("outputs", [])),
        "n_params": len(n.get("params", {})),
    } for n in nodes]
    _print_json({"count": len(rows), "nodes": rows})
    return 0


def cmd_catalog_show(args: argparse.Namespace) -> int:
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, f"/api/catalog/{args.node_type}")
        if code:
            return code
        if data:
            _print_json(data)
            return 0
        print(f"error: node type '{args.node_type}' not in catalog", file=sys.stderr)
        return 1
    catalog = _load_catalog()
    found = next((n for n in catalog.get("nodes", []) if n["type"] == args.node_type), None)
    if not found:
        print(f"error: node type '{args.node_type}' not in catalog", file=sys.stderr)
        return 1
    _print_json(found)
    return 0


def _all_templates(args: argparse.Namespace) -> tuple[int, list[dict[str, Any]]]:
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/templates")
        if code:
            return code, []
        if isinstance(data, dict) and "templates" in data:
            return 0, data["templates"]
        return 0, data
    from harness_core.templates import ALL_TEMPLATES

    return 0, ALL_TEMPLATES


def cmd_templates_list(args: argparse.Namespace) -> int:
    code, templates = _all_templates(args)
    if code:
        return code
    rows = [{
        "id": t["id"],
        "name": t.get("name"),
        "description": (t.get("description") or "")[:160],
    } for t in templates]
    _print_json({"count": len(rows), "templates": rows})
    return 0


def cmd_templates_get(args: argparse.Namespace) -> int:
    code, templates = _all_templates(args)
    if code:
        return code
    found = next((t for t in templates if t.get("id") == args.template_id), None)
    if not found:
        print(f"error: template '{args.template_id}' not found", file=sys.stderr)
        return 1
    if args.out:
        _write_out(args.out, found.get("graph_json", found))
    _print_json(found)
    return 0


# ---------------------------------------------------------------------------
# Graph inspection + editing (pure-local verbs from the legacy CLI)
# ---------------------------------------------------------------------------


def cmd_validate(args: argparse.Namespace) -> int:
    """Compile-check the graph. Legacy `validate` ran a 1-bar backtest against
    the backend; the harness runs the validator + compiler in-process."""
    graph = _load_graph(args)
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/validate", {"graph": graph})
        if code == 3:
            return 3
        result = data
    else:
        from harness_core.api import validate_graph_request

        result = validate_graph_request(graph)
    if not result.get("ok"):
        _print_json({
            "valid": False,
            "errors": result.get("errors", []),
            "warnings": result.get("warnings", []),
        })
        return 1
    _print_json({
        "valid": True,
        "n_nodes": len(graph.get("nodes", [])),
        "n_edges": len(graph.get("edges", [])),
        "warnings": result.get("warnings", []),
    })
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    """Show what's changed in current_graph.json since the workspace was set up."""
    if not INIT_PATH.exists():
        # First call — snapshot now and report no diff
        if GRAPH_PATH.exists():
            INIT_PATH.write_text(GRAPH_PATH.read_text())
        _print_json({"first_call": True, "message": "snapshotted; subsequent calls will show diff"})
        return 0
    init_g = json.loads(INIT_PATH.read_text())
    cur_g = _load_graph(args)

    init_nodes = {n["id"]: n for n in init_g.get("nodes", [])}
    cur_nodes = {n["id"]: n for n in cur_g.get("nodes", [])}

    added = sorted(set(cur_nodes) - set(init_nodes))
    removed = sorted(set(init_nodes) - set(cur_nodes))
    param_changes: list[dict[str, Any]] = []
    for nid in sorted(set(init_nodes) & set(cur_nodes)):
        init_p = (init_nodes[nid].get("data") or {}).get("params") or {}
        cur_p = (cur_nodes[nid].get("data") or {}).get("params") or {}
        if init_p != cur_p:
            param_changes.append({
                "node_id": nid,
                "type": cur_nodes[nid].get("type"),
                "before": init_p,
                "after": cur_p,
            })
    _print_json({
        "added": added,
        "removed": removed,
        "param_changes": param_changes,
        "edges_before": len(init_g.get("edges", [])),
        "edges_after": len(cur_g.get("edges", [])),
    })
    return 0


def cmd_summary(args: argparse.Namespace) -> int:
    """One-shot summary of the current graph — useful as the agent's first read."""
    g = _load_graph(args)
    nodes = g.get("nodes", [])
    edges = g.get("edges", [])
    by_type: dict[str, int] = {}
    for n in nodes:
        by_type[n.get("type", "?")] = by_type.get(n.get("type", "?"), 0) + 1
    feed = next((n for n in nodes if n.get("type") == "price-feed"), None)
    sizing = next((n for n in nodes if (n.get("type") or "").endswith("sizing") or n.get("type") == "fixed-percentage"), None)
    stop = next((n for n in nodes if n.get("type") == "stop-loss"), None)
    tp = next((n for n in nodes if n.get("type") == "take-profit"), None)
    _print_json({
        "n_nodes": len(nodes), "n_edges": len(edges),
        "by_type": by_type,
        "price_feed": (feed or {}).get("data", {}).get("params") if feed else None,
        "sizing": (sizing or {}).get("data", {}).get("params") if sizing else None,
        "stop_loss": (stop or {}).get("data", {}).get("params") if stop else None,
        "take_profit": (tp or {}).get("data", {}).get("params") if tp else None,
        "node_ids": [n["id"] for n in nodes],
    })
    return 0


def cmd_node_set(args: argparse.Namespace) -> int:
    """Programmatic update of one node's params. Lower error-surface than freehand JSON edit.

    Usage:
      harness node-set <node_id> --param key=value [--param key=value …]

    Values are parsed as JSON when possible (so `period=14` is int,
    `type=trailing_pct` becomes a string). Quote multi-word strings.
    """
    graph_file = _graph_file(args)
    g = _load_graph(args)
    node = next((n for n in g.get("nodes", []) if n.get("id") == args.node_id), None)
    if node is None:
        print(f"error: node id '{args.node_id}' not in graph", file=sys.stderr)
        return 1
    params = node.setdefault("data", {}).setdefault("params", {})
    changed: dict[str, Any] = {}
    for spec in args.param or []:
        if "=" not in spec:
            print(f"error: bad --param '{spec}', use key=value", file=sys.stderr)
            return 2
        k, _, raw = spec.partition("=")
        try:
            value = json.loads(raw)
        except Exception:  # noqa: BLE001
            value = raw
        params[k] = value
        changed[k] = value
    graph_file.write_text(json.dumps(g, indent=2))
    _print_json({"node_id": args.node_id, "changed_params": changed, "all_params": params})
    return 0


# ---------------------------------------------------------------------------
# Backtests
# ---------------------------------------------------------------------------


def _run_backtest(
    args: argparse.Namespace,
    graph: dict[str, Any],
    start: str,
    end: str,
    *,
    capital: float = 10_000.0,
    timeframe: str | None = None,
) -> tuple[int, dict[str, Any]]:
    backend = _backend_url(args)
    body = {
        "graph_json": graph,
        "start_date": start,
        "end_date": end,
        "initial_capital": capital,
    }
    if timeframe:
        body["timeframe_override"] = timeframe
    if backend:
        return _http(backend, "/api/backtest", body)
    from harness_core.api import BacktestRequest, run_backtest

    return 0, run_backtest(BacktestRequest(**body))


def cmd_backtest_run(args: argparse.Namespace) -> int:
    """Full backtest over an explicit window. Persists the full payload to
    <workspace>/latest_backtest.json for significance-test / factor-decompose."""
    graph = _load_graph(args)
    code, data = _run_backtest(
        args, graph, args.start, args.end,
        capital=args.capital, timeframe=args.timeframe,
    )
    if code:
        _print_json(data)
        return code
    _save_workspace_file(LATEST_BACKTEST_FILENAMES[0], data)
    _write_out(getattr(args, "out", None), data)
    _print_json({
        "status": data.get("status"),
        "start": args.start,
        "end": args.end,
        "metrics": data.get("metrics", {}),
        "n_trades": len(data.get("trades", []) or []),
        "window_adjustment": data.get("window_adjustment"),
        "zero_trade_diagnosis": data.get("zero_trade_diagnosis"),
        "error": data.get("error"),
        "error_code": data.get("error_code"),
        "saved": str(WORKSPACE / LATEST_BACKTEST_FILENAMES[0]) if WORKSPACE.is_dir() else None,
    })
    return 0 if data.get("status") == "ok" else 1


def cmd_quick_backtest(args: argparse.Namespace) -> int:
    """Fast sanity backtest — last `days` days only. Use to verify a change isn't catastrophic."""
    from datetime import datetime, timedelta, timezone

    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(args.days))
    graph = _load_graph(args)
    code, data = _run_backtest(
        args, graph, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"),
    )
    if code:
        if data:
            _print_json(data)
        return code
    _save_workspace_file(LATEST_BACKTEST_FILENAMES[0], data)
    m = data.get("metrics", {})
    _print_json({
        "status": data.get("status"),
        "days": args.days,
        "trades": m.get("trade_count"),
        "return_pct": m.get("total_return_pct"),
        "sharpe": m.get("sharpe_ratio"),
        "max_dd_pct": m.get("max_drawdown_pct"),
        "win_rate": m.get("win_rate"),
        "data_source": m.get("data_source"),
    })
    return 0 if data.get("status") == "ok" else 1


# ---------------------------------------------------------------------------
# Walk-forward + significance + cost model + gates
# ---------------------------------------------------------------------------


def cmd_walk_forward(args: argparse.Namespace) -> int:
    """Rolling train/test walk-forward over the graph. Runs one in-process
    backtest per window and aggregates a WalkForwardReport (the input the
    `gate` verbs consume). Saves LATEST_WALK_FORWARD.json into the workspace."""
    from datetime import datetime, timedelta, timezone

    graph = _load_graph(args)

    end_dt = (
        datetime.fromisoformat(args.end).replace(tzinfo=None)
        if args.end else datetime.now(timezone.utc).replace(tzinfo=None)
    )
    start_dt = (
        datetime.fromisoformat(args.start).replace(tzinfo=None)
        if args.start else end_dt - timedelta(days=365)
    )

    from harness_core.engine.walkforward.report import WalkForwardReport, WalkForwardWindow

    windows: list[WalkForwardWindow] = []
    errors: list[dict[str, Any]] = []
    cursor = start_dt
    while True:
        train_start = cursor
        train_end = train_start + timedelta(days=args.window)
        test_start = train_end
        test_end = test_start + timedelta(days=args.test_window)
        if test_end > end_dt:
            break

        results: dict[str, dict[str, Any]] = {}
        for label, (s, e) in {
            "train": (train_start, train_end),
            "test": (test_start, test_end),
        }.items():
            code, data = _run_backtest(
                args, graph, s.strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"),
                capital=args.capital,
            )
            if code == 3:
                return 3
            if code or data.get("status") != "ok":
                errors.append({
                    "window": label,
                    "start": s.strftime("%Y-%m-%d"),
                    "end": e.strftime("%Y-%m-%d"),
                    "error": data.get("error") or data,
                })
                data = {}
            results[label] = data

        def _m(label: str, key: str, default: float = 0.0) -> Any:
            return (results[label].get("metrics") or {}).get(key, default)

        windows.append(WalkForwardWindow(
            train_start=train_start,
            train_end=train_end,
            test_start=test_start,
            test_end=test_end,
            train_sharpe=float(_m("train", "sharpe_ratio") or 0.0),
            test_sharpe=float(_m("test", "sharpe_ratio") or 0.0),
            train_trades=int(_m("train", "trade_count", 0) or 0),
            test_trades=int(_m("test", "trade_count", 0) or 0),
            train_max_dd=float(_m("train", "max_drawdown_pct") or 0.0),
            test_max_dd=float(_m("test", "max_drawdown_pct") or 0.0),
            test_returns=_returns_from_equity(results["test"].get("equity_curve", []) or []),
        ))
        cursor = cursor + timedelta(days=args.step)

    report = WalkForwardReport(windows=windows)
    out = report.to_dict()
    if errors:
        out["window_errors"] = errors
    _save_workspace_file(LATEST_WALK_FORWARD_FILENAME, out)
    _write_out(getattr(args, "out", None), out)
    _print_json(out)
    return 0 if out.get("mean_oos_sharpe", 0) > 0 else 1


def _load_returns_for_stats(args: argparse.Namespace) -> list[float] | None:
    """Returns series for significance-test: --returns file, else the latest
    backtest artifact in the workspace, else the walk-forward OOS returns."""
    path = getattr(args, "returns", None)
    if path:
        payload = json.loads(Path(path).read_text())
        if isinstance(payload, list):
            return [float(x) for x in payload]
        if isinstance(payload, dict):
            for key in ("returns", "daily_returns"):
                if isinstance(payload.get(key), list):
                    return [float(x) for x in payload[key]]
            if isinstance(payload.get("equity_curve"), list):
                return _returns_from_equity(payload["equity_curve"])
        return None
    for name in LATEST_BACKTEST_FILENAMES:
        f = WORKSPACE / name
        if f.exists():
            payload = json.loads(f.read_text())
            returns = (
                payload.get("daily_returns")
                or payload.get("returns")
                or _returns_from_equity(payload.get("equity_curve", []) or [])
            )
            if returns:
                return [float(x) for x in returns]
    wf = WORKSPACE / LATEST_WALK_FORWARD_FILENAME
    if wf.exists():
        payload = json.loads(wf.read_text())
        out: list[float] = []
        for w in payload.get("windows", []):
            out.extend(float(x) for x in w.get("test_returns", []))
        if out:
            return out
    return None


def cmd_significance_test(args: argparse.Namespace) -> int:
    """Sharpe CI + autocorr-corrected t-stat + sign-permutation test on the
    latest backtest returns (legacy verb; now computed fully in-process)."""
    returns = _load_returns_for_stats(args)
    if not returns or len(returns) < 3:
        print(
            "error: no returns found — run `harness backtest run` first, or pass "
            "--returns FILE (JSON list, or object with returns/daily_returns/equity_curve)",
            file=sys.stderr,
        )
        return 2
    import numpy as np

    from harness_core.engine.stats.significance import (
        permutation_test,
        sharpe_with_ci,
        t_stat_mean,
    )

    r = np.asarray(returns, dtype=float)
    ci = sharpe_with_ci(r)
    t = t_stat_mean(r)
    perm = permutation_test(r, n_permutations=args.n_permutations)
    _print_json({
        "n_returns": len(returns),
        "sharpe": ci.sharpe,
        "sharpe_ci_lower": ci.ci_lower,
        "sharpe_ci_upper": ci.ci_upper,
        "ci_alpha": ci.alpha,
        "t_stat": t.t_stat,
        "p_value": t.p_value,
        "autocorr_corrected": t.autocorr_corrected,
        "effective_n": t.effective_n,
        "permutation": {
            "real_sharpe": perm.real_sharpe,
            "percentile": perm.percentile,
            "n_permutations": perm.n_permutations,
        },
    })
    return 0


def cmd_cost_model(args: argparse.Namespace) -> int:
    """Round-trip cost for a venue+asset+notional combination (in-process)."""
    body = {
        "venue": args.venue,
        "asset": args.asset,
        "notional_usd": args.notional,
        "side": args.side,
        "hours_held": args.hours_held,
        "funding_rate_per_window": args.funding_rate,
    }
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/cost-model", body)
        if code:
            return code
    else:
        from harness_core.api import CostModelRequest, cost_model

        data = cost_model(CostModelRequest(**body))
    _print_json(data)
    return 0


def _load_wfr(args: argparse.Namespace) -> dict[str, Any] | None:
    path = getattr(args, "wfr", None)
    if path:
        return json.loads(Path(path).read_text())
    f = WORKSPACE / LATEST_WALK_FORWARD_FILENAME
    if f.exists():
        return json.loads(f.read_text())
    return None


def cmd_gate(args: argparse.Namespace) -> int:
    """Run a single named gate (or `all`). `lookahead` is graph-only; the
    other gates consume the walk-forward report (--wfr PATH, defaulting to
    <workspace>/LATEST_WALK_FORWARD.json written by `harness walkforward run`)."""
    graph = _load_graph(args)
    gate_name = args.gate_name

    if gate_name == "lookahead":
        backend = _backend_url(args)
        if backend:
            code, data = _http(backend, "/api/gates/lookahead", {"graph": graph})
            if code:
                return code
        else:
            from harness_core.api import GateLookaheadRequest, gate_lookahead

            data = gate_lookahead(GateLookaheadRequest(graph=graph))
        _print_json(data)
        return 0 if data.get("passed") else 1

    wfr = _load_wfr(args)
    if wfr is None:
        print(
            f"error: gate '{gate_name}' needs a walk-forward report — run "
            "`harness walkforward run` first or pass --wfr PATH",
            file=sys.stderr,
        )
        return 2

    body: dict[str, Any] = {"graph": graph, "wfr": wfr}
    if gate_name == "sample-size":
        body["min_trades"] = args.min_trades
    elif gate_name == "costs":
        body["min_ratio"] = args.min_ratio
        body["cost_per_trade_bps"] = args.cost_bps
    elif gate_name == "oos-gap":
        body["max_sharpe_gap"] = args.max_gap
    elif gate_name == "leverage":
        body["cap"] = args.cap
    elif gate_name == "significance":
        body["min_t_stat"] = args.min_t
    elif gate_name == "all":
        body.update({
            "min_trades": args.min_trades,
            "min_ratio": args.min_ratio,
            "cost_per_trade_bps": args.cost_bps,
            "max_sharpe_gap": args.max_gap,
            "cap": args.cap,
            "min_t_stat": args.min_t,
        })

    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, f"/api/gates/{gate_name}", body)
        if code:
            return code
    else:
        from harness_core import api as _api

        fn = {
            "sample-size": _api.gate_sample_size,
            "costs": _api.gate_costs,
            "oos-gap": _api.gate_oos_gap,
            "leverage": _api.gate_leverage,
            "significance": _api.gate_significance,
            "all": _api.gate_all,
        }[gate_name]
        data = fn(_api.GateOnReportRequest(**body))

    _print_json(data)
    if gate_name == "all" and "markdown" in data:
        try:
            (WORKSPACE / "GATE_REPORT.md").write_text(data["markdown"], encoding="utf-8")
        except OSError:
            pass
    return 0 if data.get("passed") else 1


# ---------------------------------------------------------------------------
# Mining / market-state / events / factors / universes
# ---------------------------------------------------------------------------


def _load_json_file(path: str) -> Any:
    return json.loads(Path(path).read_text())


def _mine_data_or_exit(args: argparse.Namespace, flag: str, verb: str) -> Any:
    path = getattr(args, flag.replace("-", "_"), None)
    if not path:
        # Legacy CLI printed a "not yet wired to fetcher" error here; the
        # standalone harness accepts caller-supplied arrays instead.
        print(json.dumps(
            {"error": f"mine {verb} requires data; pass --{flag} FILE (JSON)"},
            indent=2,
        ))
        sys.exit(2)
    return _load_json_file(path)


def _parse_lags(raw: str) -> list[int]:
    return [int(x) for x in str(raw).split(",") if str(x).strip()]


def cmd_mine_autocorrelation(args: argparse.Namespace) -> int:
    data = _mine_data_or_exit(args, "returns-file", "autocorrelation")
    returns = data if isinstance(data, list) else data.get("returns", [])
    from harness_core.api import MineAutocorrelationBody, mine_autocorrelation

    _print_json(mine_autocorrelation(MineAutocorrelationBody(
        returns=[float(x) for x in returns], lags=_parse_lags(args.lags),
    )))
    return 0


def cmd_mine_conditional_moment(args: argparse.Namespace) -> int:
    data = _mine_data_or_exit(args, "data-file", "conditional-moment")
    from harness_core.api import MineCondMomentBody, mine_conditional_moment

    _print_json(mine_conditional_moment(MineCondMomentBody(
        condition=[bool(x) for x in data.get("condition", [])],
        target=[float(x) for x in data.get("target", [])],
    )))
    return 0


def cmd_mine_regime_conditional(args: argparse.Namespace) -> int:
    data = _mine_data_or_exit(args, "data-file", "regime-conditional")
    from harness_core.api import MineRegimeCondBody, mine_regime_conditional

    _print_json(mine_regime_conditional(MineRegimeCondBody(
        regime=args.regime,
        metric=args.metric,
        regimes=[str(x) for x in data.get("regimes", [])],
        target=[float(x) for x in data.get("target", [])],
    )))
    return 0


def cmd_mine_event_response(args: argparse.Namespace) -> int:
    data = _mine_data_or_exit(args, "data-file", "event-response")
    from harness_core.api import MineEventResponseBody, mine_event_response

    _print_json(mine_event_response(MineEventResponseBody(
        target=[float(x) for x in data.get("target", [])],
        event_indices=[int(x) for x in data.get("event_indices", [])],
        window_before=args.window_before,
        window_after=args.window_after,
    )))
    return 0


def cmd_mine_cross_asset(args: argparse.Namespace) -> int:
    data = _mine_data_or_exit(args, "data-file", "cross-asset-lag")
    from harness_core.api import MineCrossAssetBody, mine_cross_asset_lag

    _print_json(mine_cross_asset_lag(MineCrossAssetBody(
        leader=[float(x) for x in data.get("leader", [])],
        follower=[float(x) for x in data.get("follower", [])],
        lags=_parse_lags(args.lags),
    )))
    return 0


def cmd_market_state(args: argparse.Namespace) -> int:
    from harness_core.api import market_state

    _print_json(market_state(venue=args.venue, asset=args.asset))
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    from harness_core.api import events

    _print_json(events(start=args.start, end=args.end, types=args.types))
    return 0


def cmd_factor_decompose(args: argparse.Namespace) -> int:
    """Decompose the latest backtest returns against caller-supplied factor
    returns (--factors FILE: {"factor_name": [..]}), defaulting to a zero
    btc_return baseline like the legacy CLI."""
    returns = _load_returns_for_stats(args)
    if not returns:
        print(json.dumps(
            {"error": "no latest backtest returns in workspace; run `harness backtest run` "
                      "first or pass --returns FILE"},
        ), file=sys.stderr)
        return 1
    if args.factors:
        factor_returns = {k: [float(x) for x in v] for k, v in _load_json_file(args.factors).items()}
    else:
        factor_returns = {"btc_return": [0.0] * len(returns)}
    from harness_core.api import FactorDecomposeBody, factor_decompose

    _print_json(factor_decompose(FactorDecomposeBody(
        strategy_returns=returns, factor_returns=factor_returns,
    )))
    return 0


def cmd_universe_pit(args: argparse.Namespace) -> int:
    from harness_core.api import universe_pit

    _print_json(universe_pit(universe_def=args.universe_def, as_of=args.as_of))
    return 0


# ---------------------------------------------------------------------------
# Learning loop (against the harness DB)
# ---------------------------------------------------------------------------


def cmd_learning_report(args: argparse.Namespace) -> int:
    sid = _require_strategy_id(args)
    from harness_core.api import learning_report

    _print_json(learning_report(sid))
    return 0


def cmd_learning_snapshot(args: argparse.Namespace) -> int:
    sid = _require_strategy_id(args)
    from harness_core.api import learning_snapshot

    _print_json(learning_snapshot(sid))
    return 0


def cmd_learning_reoptimize(args: argparse.Namespace) -> int:
    sid = _require_strategy_id(args)
    from harness_core.api import ReoptRequest, learning_reoptimize

    _print_json(learning_reoptimize(sid, ReoptRequest(
        reason=args.reason,
        initiated_by="agent",
        sweep_budget=args.sweep_budget,
        wf_folds=args.wf_folds,
        trials_per_fold=args.trials_per_fold,
    )))
    return 0


# ---------------------------------------------------------------------------
# Brain (narrative brain on the harness Strategy row + analytic disk brain)
# ---------------------------------------------------------------------------


def cmd_brain_show(args: argparse.Namespace) -> int:
    """Preview the strategy's brain markdown — workspace BRAIN.md when present,
    else the DB copy for --strategy-id."""
    if BRAIN_FILE.exists():
        md = BRAIN_FILE.read_text(encoding="utf-8")
        _print_json({
            "exists": True,
            "source": "workspace",
            "length": len(md),
            "preview": md[:1500] + ("…" if len(md) > 1500 else ""),
        })
        return 0
    sid = _strategy_id_or_none(args)
    if sid is None:
        _print_json({"exists": False, "message": "no BRAIN.md in workspace and no --strategy-id"})
        return 0
    from harness_core.brain.brain import get_or_seed_brain

    db = _db_session()
    try:
        try:
            md = get_or_seed_brain(db, sid)
        except ValueError:
            _print_json({"exists": False, "message": f"strategy {sid} not found"})
            return 1
    finally:
        db.close()
    _print_json({
        "exists": True,
        "source": "db",
        "strategy_id": sid,
        "length": len(md),
        "preview": md[:1500] + ("…" if len(md) > 1500 else ""),
    })
    return 0


def cmd_brain_read(args: argparse.Namespace) -> int:
    sid = _strategy_id_or_none(args)
    if sid is not None:
        from harness_core.brain.brain import get_or_seed_brain

        db = _db_session()
        try:
            try:
                md = get_or_seed_brain(db, sid)
            except ValueError:
                print(f"error: strategy {sid} not found", file=sys.stderr)
                return 1
        finally:
            db.close()
        _print_json({"strategy_id": sid, "brain_md": md})
        return 0
    if BRAIN_FILE.exists():
        _print_json({
            "strategy_id": None,
            "brain_md": BRAIN_FILE.read_text(encoding="utf-8"),
            "mode": "local-fallback",
        })
        return 0
    print("error: --strategy-id required (or a workspace BRAIN.md)", file=sys.stderr)
    return 2


def cmd_brain_append(args: argparse.Namespace) -> int:
    sid = _strategy_id_or_none(args)
    if sid is not None:
        from harness_core.brain.brain import append_brain_section

        db = _db_session()
        try:
            try:
                append_brain_section(db, sid, heading=args.heading, body=args.body)
            except ValueError:
                print(f"error: strategy {sid} not found", file=sys.stderr)
                return 1
        finally:
            db.close()
        _print_json({"ok": True, "heading": args.heading})
        return 0
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with BRAIN_FILE.open("a", encoding="utf-8") as f:  # creates BRAIN.md on first write
        f.write(f"\n### {args.heading} — {stamp}\n\n{args.body}\n")
    _print_json({"ok": True, "heading": args.heading, "mode": "local-fallback"})
    return 0


def cmd_brain_milestone(args: argparse.Namespace) -> int:
    args.heading = args.type
    args.body = args.note
    return cmd_brain_append(args)


def cmd_brain_facts(args: argparse.Namespace) -> int:
    sid = _require_strategy_id(args)
    from harness_core.brain.brain import list_brain_events

    db = _db_session()
    try:
        rows = list_brain_events(db, sid, limit=args.limit)
    finally:
        db.close()
    _print_json({"strategy_id": sid, "count": len(rows), "facts": rows})
    return 0


def cmd_brain_graph(args: argparse.Namespace) -> int:
    """Analytic (second) brain JSON from the on-disk brain store."""
    sid = _require_strategy_id(args)
    from harness_core.brain.layers import get_brain_json

    _print_json({
        "strategy_id": sid,
        "brain": get_brain_json(sid),
        "guidance": {"forecast_nodes": FORECAST_HYPOTHESIS_GUIDANCE},
    })
    return 0


def cmd_brain_layers(args: argparse.Namespace) -> int:
    """Brain layer summaries. The standalone harness ships the analytic
    ('second') brain layer only — the product's actual/forecast/live layers
    are not vendored."""
    sid = _require_strategy_id(args)
    from harness_core.brain.layers import get_brain_json

    second = get_brain_json(sid)
    maturation = second.get("maturation") if isinstance(second.get("maturation"), dict) else {}
    identity = second.get("identity") if isinstance(second.get("identity"), dict) else {}
    evidence = second.get("evidence") if isinstance(second.get("evidence"), dict) else {}
    _print_json({
        "strategy_id": sid,
        "layers": {"second": second},
        "layer_summaries": {
            "second": {
                "summary": identity.get("summary") or maturation.get("capability") or "",
                "evidence_count": int(evidence.get("total_trades") or 0),
                "stage": maturation.get("stage", "embryonic"),
                "regimes_observed": int(maturation.get("regimes_observed") or 0),
            },
        },
        "note": "actual/forecast/live layers are product-only; the standalone "
                "harness ships the analytic (second) brain layer",
        "guidance": {"forecast_nodes": FORECAST_HYPOTHESIS_GUIDANCE},
    })
    return 0


# ---------------------------------------------------------------------------
# Creation gym
# ---------------------------------------------------------------------------


def cmd_creation_affordances(args: argparse.Namespace) -> int:
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/creation/affordances")
        if code:
            return code
        _print_json(data)
        return 0
    from harness_core.engine.creation.affordance import build_affordance_map

    _print_json(build_affordance_map())
    return 0


def cmd_creation_compile_recipe(args: argparse.Namespace) -> int:
    recipe = _load_json_file(args.path)
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/creation/compile-recipe", {"recipe": recipe})
        if code:
            _print_json(data)
            return code
        _write_out(getattr(args, "out", None), data.get("graph", data))
        _print_json(data)
        return 0

    from harness_core.compiler.compiler import compile_graph
    from harness_core.compiler.validator import ValidationError, validate_graph
    from harness_core.engine.creation.recipes import compile_recipe

    try:
        graph = compile_recipe(recipe)
        validate_graph(graph)
        compiled = compile_graph(graph, strategy_id=args.strategy_id)
    except ValidationError as e:
        _print_json({"valid": False, "error": e.to_dict()})
        return 1
    except ValueError as e:
        _print_json({"valid": False, "error": str(e)})
        return 1
    _write_out(getattr(args, "out", None), graph)
    _print_json({
        "valid": True,
        "strategy_id": compiled.strategy_id,
        "node_count": len(graph.get("nodes", [])),
        "edge_count": len(graph.get("edges", [])),
        "graph": graph,
    })
    return 0


def cmd_creation_score(args: argparse.Namespace) -> int:
    metrics = _load_json_file(args.path)
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/creation/score", {"metrics": metrics})
        if code:
            return code
        _print_json(data)
        return 0
    from harness_core.engine.creation.scoring import score_candidate

    _print_json(score_candidate(metrics))
    return 0


def cmd_creation_benchmark(args: argparse.Namespace) -> int:
    backend = _backend_url(args)
    if backend:
        code, data = _http(backend, "/api/creation/benchmark", {})
        if code:
            return code
        _print_json(data)
        return 0
    from harness_core.engine.creation.benchmark import run_creation_benchmark

    _print_json(run_creation_benchmark())
    return 0


# ---------------------------------------------------------------------------
# Pine import / export
# ---------------------------------------------------------------------------


def cmd_import_pine(args: argparse.Namespace) -> int:
    pine_path = Path(args.path)
    if not pine_path.exists():
        print(f"error: {pine_path} not found", file=sys.stderr)
        return 1
    from harness_core.pine_importer.mapper import import_pine_to_graph

    kwargs: dict[str, Any] = {}
    if args.asset:
        kwargs["asset"] = args.asset
    if args.timeframe:
        kwargs["timeframe"] = args.timeframe
    if args.exchange:
        kwargs["exchange"] = args.exchange
    try:
        graph, summary = import_pine_to_graph(pine_path.read_text(encoding="utf-8"), **kwargs)
    except Exception as e:  # noqa: BLE001 — parse/map/validate errors are user errors
        detail = e.to_dict() if hasattr(e, "to_dict") else str(e)
        _print_json({"valid": False, "error": detail})
        return 1
    try:
        from dataclasses import asdict

        summary_dict = asdict(summary)
    except TypeError:
        summary_dict = vars(summary)
    _write_out(getattr(args, "out", None), graph)
    _print_json({
        "valid": True,
        "n_nodes": len(graph.get("nodes", [])),
        "n_edges": len(graph.get("edges", [])),
        "summary": summary_dict,
        "graph": graph,
    })
    return 0


def cmd_export_pine(args: argparse.Namespace) -> int:
    graph = _load_graph(args)
    from harness_core.compiler.compiler import compile_graph
    from harness_core.compiler.validator import ValidationError
    from harness_core.exporters.pine_script import PineTranspileError, transpile_to_pine

    try:
        compiled = compile_graph(graph, strategy_id="export")
        export = transpile_to_pine(compiled, strategy_name=args.name)
    except (ValidationError, PineTranspileError) as e:
        detail = e.to_dict() if hasattr(e, "to_dict") else str(e)
        _print_json({"ok": False, "error": detail})
        return 1
    if args.out:
        Path(args.out).write_text(export.pine_script, encoding="utf-8")
        _print_json({
            "ok": True,
            "out": args.out,
            "warnings": export.warnings,
            "unsupported_nodes": export.unsupported_nodes,
        })
        return 0
    _print_json({
        "ok": True,
        "pine_script": export.pine_script,
        "warnings": export.warnings,
        "unsupported_nodes": export.unsupported_nodes,
    })
    return 0


# ---------------------------------------------------------------------------
# Product-only legacy verbs kept as explicit stubs (verb surface preserved)
# ---------------------------------------------------------------------------


def cmd_hypothesis_best_of_n(args: argparse.Namespace) -> int:
    print(json.dumps(
        {"error": "hypothesis best-of-n requires an LLM provider bridge — "
                  "not included in the standalone harness"},
        indent=2,
    ))
    return 2


def cmd_stock_tools_stub(args: argparse.Namespace) -> int:
    print(json.dumps(
        {"error": "stock-tools requires an Alpaca-wired build — "
                  "not included in the standalone harness"},
        indent=2,
    ))
    return 2


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _add_graph_arg(p: argparse.ArgumentParser, positional: bool = False) -> None:
    if positional:
        p.add_argument("graph_path", nargs="?", default=None,
                       help="Graph JSON path (default: <workspace>/current_graph.json)")
    p.add_argument("--graph", default=None,
                   help="Graph JSON path (default: <workspace>/current_graph.json)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harness",
        description="Agent-facing CLI for the standalone trading agent harness.",
    )
    parser.add_argument(
        "--backend-url", default=None,
        help="Optional harness-api base URL (default: run in-process). "
             "Also read from HARNESS_BACKEND_URL / KVANTS_BACKEND_URL.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # ── catalog ───────────────────────────────────────────────────────
    p_cat = sub.add_parser("catalog", help="Node catalog")
    cat_sub = p_cat.add_subparsers(dest="catalog_cmd", required=True)
    p_cl = cat_sub.add_parser("list", help="List node types")
    p_cl.add_argument("--category", default=None, help="Filter by category")
    p_cl.set_defaults(func=cmd_catalog_list)
    p_cs = cat_sub.add_parser("show", help="Print full spec for one node type")
    p_cs.add_argument("node_type")
    p_cs.set_defaults(func=cmd_catalog_show)

    # legacy aliases
    p_list = sub.add_parser("list-nodes", help="List available node types (alias of `catalog list`).")
    p_list.add_argument("--category", default=None, help="Filter by category")
    p_list.set_defaults(func=cmd_catalog_list)
    p_desc = sub.add_parser("describe-node", help="Print full spec for one node type (alias of `catalog show`).")
    p_desc.add_argument("node_type")
    p_desc.set_defaults(func=cmd_catalog_show)

    # ── templates ─────────────────────────────────────────────────────
    p_tpl = sub.add_parser("templates", help="Built-in strategy templates")
    sub_tpl = p_tpl.add_subparsers(dest="tpl_cmd", required=True)
    p_tpl_list = sub_tpl.add_parser("list", help="List available templates")
    p_tpl_list.set_defaults(func=cmd_templates_list)
    p_tpl_get = sub_tpl.add_parser("get", help="Print one template (with its graph)")
    p_tpl_get.add_argument("template_id")
    p_tpl_get.add_argument("--out", default=None, help="Write the template graph JSON to this path")
    p_tpl_get.set_defaults(func=cmd_templates_get)

    # ── graph group + legacy validate ─────────────────────────────────
    p_graph = sub.add_parser("graph", help="Graph operations")
    graph_sub = p_graph.add_subparsers(dest="graph_cmd", required=True)
    p_gv = graph_sub.add_parser("validate", help="Validate a graph against the compiler")
    _add_graph_arg(p_gv, positional=True)
    p_gv.set_defaults(func=cmd_validate)

    p_val = sub.add_parser("validate", help="Validate the current graph (alias of `graph validate`).")
    _add_graph_arg(p_val)
    p_val.set_defaults(func=cmd_validate)

    p_diff = sub.add_parser("diff", help="Show changes since workspace init.")
    _add_graph_arg(p_diff)
    p_diff.set_defaults(func=cmd_diff)

    p_sum = sub.add_parser("summary", help="One-shot snapshot of the current graph (token-efficient).")
    _add_graph_arg(p_sum)
    p_sum.set_defaults(func=cmd_summary)

    p_set = sub.add_parser("node-set", help="Update params on one node by id. Safer than free-form edit.")
    p_set.add_argument("node_id", help="e.g. n_ema_fast")
    p_set.add_argument("--param", action="append", default=[],
                       help="key=value (JSON-parsed if possible). Repeatable.")
    _add_graph_arg(p_set)
    p_set.set_defaults(func=cmd_node_set)

    # ── backtest ──────────────────────────────────────────────────────
    p_bt = sub.add_parser("backtest", help="Backtests")
    bt_sub = p_bt.add_subparsers(dest="bt_cmd", required=True)
    p_btr = bt_sub.add_parser("run", help="Run a backtest over an explicit window")
    _add_graph_arg(p_btr, positional=True)
    p_btr.add_argument("--start", required=True, help="ISO date")
    p_btr.add_argument("--end", required=True, help="ISO date")
    p_btr.add_argument("--timeframe", default=None, help="Override the price-feed timeframe")
    p_btr.add_argument("--capital", type=float, default=10_000.0)
    p_btr.add_argument("--out", default=None, help="Write the full backtest payload to this path")
    p_btr.set_defaults(func=cmd_backtest_run)

    p_qb = sub.add_parser("quick-backtest", help="Quick sanity backtest")
    p_qb.add_argument("--days", default=30, help="Lookback window in days (default 30)")
    _add_graph_arg(p_qb)
    p_qb.set_defaults(func=cmd_quick_backtest)

    # ── walk-forward ──────────────────────────────────────────────────
    def _wf_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("--window", type=int, default=90, help="Train window days (default 90)")
        p.add_argument("--step", type=int, default=30, help="Step days (default 30)")
        p.add_argument("--test-window", type=int, default=30, help="Test window days (default 30)")
        p.add_argument("--start", help="Start date ISO (default: 1y ago)")
        p.add_argument("--end", help="End date ISO (default: today)")
        p.add_argument("--capital", type=float, default=10_000.0)
        p.add_argument("--out", default=None, help="Write the report JSON to this path")
        p.set_defaults(func=cmd_walk_forward)

    p_wfg = sub.add_parser("walkforward", help="Walk-forward analysis")
    wf_sub = p_wfg.add_subparsers(dest="wf_cmd", required=True)
    p_wfr = wf_sub.add_parser("run", help="Run rolling-window OOS walk-forward")
    _add_graph_arg(p_wfr, positional=True)
    _wf_args(p_wfr)

    p_wf = sub.add_parser("walk-forward", help="Run rolling-window OOS backtest (alias of `walkforward run`)")
    _add_graph_arg(p_wf)
    _wf_args(p_wf)

    # ── significance-test ─────────────────────────────────────────────
    p_sig = sub.add_parser("significance-test", help="Run significance test on latest backtest returns")
    p_sig.add_argument("--n-permutations", type=int, default=1000)
    p_sig.add_argument("--returns", default=None,
                       help="JSON file with a returns list (or object with returns/daily_returns/equity_curve)")
    p_sig.set_defaults(func=cmd_significance_test)

    # ── cost-model ────────────────────────────────────────────────────
    p_cm = sub.add_parser("cost-model", help="Query round-trip cost for a venue+asset+notional")
    p_cm.add_argument("--venue", required=True, help="binance | bybit | okx | hyperliquid")
    p_cm.add_argument("--asset", required=True, help="e.g. BTC-USDT-PERP")
    p_cm.add_argument("--notional", type=float, required=True)
    p_cm.add_argument("--side", default="long", choices=["long", "short"])
    p_cm.add_argument("--hours-held", type=float, default=1.0)
    p_cm.add_argument("--funding-rate", type=float, default=0.0001)
    p_cm.set_defaults(func=cmd_cost_model)

    # ── gate group ────────────────────────────────────────────────────
    p_gate = sub.add_parser("gate", help="Run pre-trade validation gates on the graph")
    gate_sub = p_gate.add_subparsers(dest="gate_name", required=True)
    for g_name, help_text in [
        ("sample-size", "Minimum OOS trade count check"),
        ("costs", "Edge-vs-cost ratio check"),
        ("oos-gap", "IS-OOS Sharpe gap check"),
        ("lookahead", "Static lookahead pattern check (graph-only)"),
        ("leverage", "Leverage x max_dd cap check"),
        ("significance", "Autocorr-corrected t-stat check"),
        ("all", "Run all gates and write GATE_REPORT.md"),
    ]:
        p_g = gate_sub.add_parser(g_name, help=help_text)
        _add_graph_arg(p_g)
        if g_name != "lookahead":
            p_g.add_argument("--wfr", default=None,
                             help="Walk-forward report JSON (default: <workspace>/LATEST_WALK_FORWARD.json)")
        if g_name in ("sample-size", "all"):
            p_g.add_argument("--min-trades", type=int, default=20)
        if g_name in ("costs", "all"):
            p_g.add_argument("--min-ratio", type=float, default=3.0)
            p_g.add_argument("--cost-bps", type=float, default=10.0)
        if g_name in ("oos-gap", "all"):
            p_g.add_argument("--max-gap", type=float, default=0.5)
        if g_name in ("leverage", "all"):
            p_g.add_argument("--cap", type=float, default=100.0)
        if g_name in ("significance", "all"):
            p_g.add_argument("--min-t", type=float, default=2.0)
        p_g.set_defaults(func=cmd_gate)

    # ── mine subcommand group ─────────────────────────────────────────
    p_mine = sub.add_parser("mine", help="Statistics mining for edge discovery (caller supplies data arrays)")
    mine_sub = p_mine.add_subparsers(dest="mine_cmd", required=True)

    p_ma = mine_sub.add_parser("autocorrelation", help="Compute autocorrelation at lags")
    p_ma.add_argument("--asset", default=None, help="Label only (data comes from --returns-file)")
    p_ma.add_argument("--timeframe", default="1h")
    p_ma.add_argument("--lags", default="1,4,24", help="Comma-separated lag list")
    p_ma.add_argument("--returns-file", default=None, help="JSON list of returns (or {returns: [..]})")
    p_ma.set_defaults(func=cmd_mine_autocorrelation)

    p_mc = mine_sub.add_parser("conditional-moment", help="Conditional vs unconditional moment")
    p_mc.add_argument("--asset", default=None, help="Label only")
    p_mc.add_argument("--condition", default=None, help="Label only, e.g. funding>0.05%%")
    p_mc.add_argument("--target", default=None, help="Label only, e.g. return_1h")
    p_mc.add_argument("--data-file", default=None, help="JSON {condition: [bool..], target: [float..]}")
    p_mc.set_defaults(func=cmd_mine_conditional_moment)

    p_mr = mine_sub.add_parser("regime-conditional", help="Metric only on rows in a regime")
    p_mr.add_argument("--asset", default=None, help="Label only")
    p_mr.add_argument("--regime", required=True)
    p_mr.add_argument("--metric", default="mean")
    p_mr.add_argument("--data-file", default=None, help="JSON {regimes: [str..], target: [float..]}")
    p_mr.set_defaults(func=cmd_mine_regime_conditional)

    p_me = mine_sub.add_parser("event-response", help="Mean path around event indices")
    p_me.add_argument("--asset", default=None, help="Label only")
    p_me.add_argument("--event", default=None, help="Label only")
    p_me.add_argument("--window-before", type=int, default=4)
    p_me.add_argument("--window-after", type=int, default=12)
    p_me.add_argument("--data-file", default=None, help="JSON {target: [float..], event_indices: [int..]}")
    p_me.set_defaults(func=cmd_mine_event_response)

    p_mx = mine_sub.add_parser("cross-asset-lag", help="Cross-correlation at lags")
    p_mx.add_argument("--leader", default=None, help="Label only")
    p_mx.add_argument("--follower", default=None, help="Label only")
    p_mx.add_argument("--lags", default="1,5,15,60")
    p_mx.add_argument("--data-file", default=None, help="JSON {leader: [float..], follower: [float..]}")
    p_mx.set_defaults(func=cmd_mine_cross_asset)

    # ── market-state / events / factor-decompose / universe-pit ──────
    p_ms = sub.add_parser("market-state", help="Current market state (regime + vol + funding)")
    p_ms.add_argument("--venue", required=True)
    p_ms.add_argument("--asset", required=True)
    p_ms.set_defaults(func=cmd_market_state)

    p_ev = sub.add_parser("events", help="Upcoming events in window")
    p_ev.add_argument("--start", required=True, help="ISO date")
    p_ev.add_argument("--end", required=True, help="ISO date")
    p_ev.add_argument("--types", help="comma-separated, e.g. FOMC,CPI")
    p_ev.set_defaults(func=cmd_events)

    p_fd = sub.add_parser("factor-decompose", help="Decompose latest backtest vs known factors")
    p_fd.add_argument("--returns", default=None, help="JSON returns file (default: workspace latest backtest)")
    p_fd.add_argument("--factors", default=None, help='JSON {"factor_name": [returns..]} file')
    p_fd.set_defaults(func=cmd_factor_decompose)

    p_up = sub.add_parser("universe-pit", help="Point-in-time universe membership")
    p_up.add_argument("--universe-def", required=True)
    p_up.add_argument("--as-of", required=True, help="ISO date")
    p_up.set_defaults(func=cmd_universe_pit)

    # ── hypothesis (product-only stub) ────────────────────────────────
    p_hyp = sub.add_parser("hypothesis", help="Hypothesis tools (LLM-backed; stub in the standalone harness)")
    hyp_sub = p_hyp.add_subparsers(dest="hyp_cmd", required=True)
    p_bn = hyp_sub.add_parser("best-of-n", help="Generate N ranked hypothesis candidates (requires LLM bridge)")
    p_bn.add_argument("--n", type=int, default=5)
    p_bn.add_argument("--temperature", type=float, default=0.9)
    p_bn.add_argument("--prompt", required=True)
    p_bn.set_defaults(func=cmd_hypothesis_best_of_n)

    # ── learning loop ─────────────────────────────────────────────────
    p_lr = sub.add_parser("learning-report", help="Live-vs-backtest learning report (harness DB)")
    p_lr.add_argument("--strategy-id", type=int)
    p_lr.set_defaults(func=cmd_learning_report)

    p_ls = sub.add_parser("learning-snapshot", help="Create + persist a learning snapshot (harness DB)")
    p_ls.add_argument("--strategy-id", type=int)
    p_ls.set_defaults(func=cmd_learning_snapshot)

    p_lro = sub.add_parser("learning-reoptimize", help="Trigger a reoptimization sweep (harness DB)")
    p_lro.add_argument("--strategy-id", type=int)
    p_lro.add_argument("--reason", default="agent-decision",
                       help="Short label: decay-fail | drift-fail | cost-fail | agent-decision")
    p_lro.add_argument("--sweep-budget", type=int, default=16)
    p_lro.add_argument("--wf-folds", type=int, default=3)
    p_lro.add_argument("--trials-per-fold", type=int, default=8)
    p_lro.set_defaults(func=cmd_learning_reoptimize)

    # ── brain ─────────────────────────────────────────────────────────
    p_brain = sub.add_parser("brain", help="Strategy brain markdown, facts, and analytic layers")
    sub_brain = p_brain.add_subparsers(dest="brain_cmd", required=True)

    p_bs = sub_brain.add_parser("show", help="Preview the brain markdown (workspace BRAIN.md or DB)")
    p_bs.add_argument("--strategy-id", type=int)
    p_bs.set_defaults(func=cmd_brain_show)

    p_br = sub_brain.add_parser("read", help="Print the full brain markdown")
    p_br.add_argument("--strategy-id", type=int,
                      help="strategy id (defaults to env HARNESS_STRATEGY_ID / KVANTS_STRATEGY_ID)")
    p_br.set_defaults(func=cmd_brain_read)

    p_ba = sub_brain.add_parser("append", help="Append heading+body to the brain's Decision Log")
    p_ba.add_argument("--strategy-id", type=int)
    p_ba.add_argument("--heading", required=True)
    p_ba.add_argument("--body", required=True)
    p_ba.set_defaults(func=cmd_brain_append)

    p_bm = sub_brain.add_parser("milestone", help="Append a structured milestone")
    p_bm.add_argument("--strategy-id", type=int)
    p_bm.add_argument("--type", required=True, choices=[
        "hypothesis-locked", "probe-passed", "probe-failed",
        "gate-pass", "gate-fail", "regime-observation", "decision", "override",
    ])
    p_bm.add_argument("--note", required=True)
    p_bm.set_defaults(func=cmd_brain_milestone)

    p_bf = sub_brain.add_parser("facts", help="Print structured brain events (harness DB)")
    p_bf.add_argument("--strategy-id", type=int)
    p_bf.add_argument("--limit", type=int, default=100)
    p_bf.set_defaults(func=cmd_brain_facts)

    p_bg = sub_brain.add_parser(
        "graph",
        help="Print the analytic brain JSON (forecast nodes are hypotheses until evidenced)",
    )
    p_bg.add_argument("--strategy-id", type=int)
    p_bg.set_defaults(func=cmd_brain_graph)

    p_bl = sub_brain.add_parser(
        "layers",
        help="Brain layer summaries (standalone harness ships the analytic layer)",
    )
    p_bl.add_argument("--strategy-id", type=int)
    p_bl.set_defaults(func=cmd_brain_layers)

    # ── creation gym + recipe alias ───────────────────────────────────
    p_creation = sub.add_parser("creation", help="Agentic strategy creation gym")
    creation_sub = p_creation.add_subparsers(dest="creation_cmd", required=True)

    p_ca = creation_sub.add_parser("affordances", help="Print node grammar for recipe creation")
    p_ca.set_defaults(func=cmd_creation_affordances)

    p_cc = creation_sub.add_parser("compile-recipe", help="Compile recipe JSON into graph JSON")
    p_cc.add_argument("path", help="Path to recipe JSON")
    p_cc.add_argument("--strategy-id", default="creation_recipe")
    p_cc.add_argument("--out", default=None, help="Write the compiled graph JSON to this path")
    p_cc.set_defaults(func=cmd_creation_compile_recipe)

    p_csc = creation_sub.add_parser("score", help="Score candidate metrics JSON")
    p_csc.add_argument("path", help="Path to candidate metrics JSON")
    p_csc.set_defaults(func=cmd_creation_score)

    p_cb = creation_sub.add_parser("benchmark", help="Run deterministic planted-edge creation benchmark")
    p_cb.set_defaults(func=cmd_creation_benchmark)

    p_recipe = sub.add_parser("recipe", help="Recipe tools")
    recipe_sub = p_recipe.add_subparsers(dest="recipe_cmd", required=True)
    p_rc = recipe_sub.add_parser("compile", help="Compile recipe JSON into graph JSON (alias of `creation compile-recipe`)")
    p_rc.add_argument("path", help="Path to recipe JSON")
    p_rc.add_argument("--strategy-id", default="creation_recipe")
    p_rc.add_argument("--out", default=None, help="Write the compiled graph JSON to this path")
    p_rc.set_defaults(func=cmd_creation_compile_recipe)

    # ── pine import / export ──────────────────────────────────────────
    p_ip = sub.add_parser("import-pine", help="Import a Pine v6 script into a node graph")
    p_ip.add_argument("path", help="Path to the .pine file")
    p_ip.add_argument("--asset", default=None, help="Asset for the price feed (default BTC/USDT:USDT)")
    p_ip.add_argument("--timeframe", default=None, help="Override the inferred timeframe")
    p_ip.add_argument("--exchange", default=None, help="Exchange for the price feed (default okx)")
    p_ip.add_argument("--out", default=None, help="Write the imported graph JSON to this path")
    p_ip.set_defaults(func=cmd_import_pine)

    p_ep = sub.add_parser("export-pine", help="Export a graph as a Pine Script v6 strategy")
    _add_graph_arg(p_ep, positional=True)
    p_ep.add_argument("--name", default="Harness Strategy", help="strategy() title in the Pine output")
    p_ep.add_argument("--out", default=None, help="Write the Pine script to this path")
    p_ep.set_defaults(func=cmd_export_pine)

    # ── stock tools (product-only stub) ───────────────────────────────
    p_stock = sub.add_parser(
        "stock-tools",
        help="Read-only stock helpers (Alpaca-backed; stub in the standalone harness)",
    )
    stock_sub = p_stock.add_subparsers(dest="stock_cmd", required=True)
    for name, help_text in [
        ("symbol-search", "Search tradable stock symbols"),
        ("data-coverage", "Cached stock data coverage"),
        ("universe-summary", "Stock universe summary"),
    ]:
        p_s = stock_sub.add_parser(name, help=help_text)
        if name == "symbol-search":
            p_s.add_argument("--query", default=None)
            p_s.add_argument("--tradable-only", action="store_true", default=True)
            p_s.add_argument("--limit", type=int, default=10)
        elif name == "data-coverage":
            p_s.add_argument("--symbol", default=None)
            p_s.add_argument("--timeframe", default=None)
            p_s.add_argument("--data-type", default=None, choices=[None, "bar", "quote", "trade"])
        p_s.set_defaults(func=cmd_stock_tools_stub)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except SystemExit:
        raise
    except BrokenPipeError:
        # stdout consumer (e.g. `| head`) closed the pipe — not an error.
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except Exception as exc:  # noqa: BLE001
        if _is_api_error(exc):
            _print_json({"error": exc.detail, "status_code": exc.status_code})  # type: ignore[attr-defined]
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
