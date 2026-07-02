"""Validator for the formula-representation DSL (PRD Req 7, Phase 1).

Clones `sandbox.py`'s AST-whitelist approach but is purpose-built for alpha
expressions. It is far smaller than the 749-line graph validator because there is
no wiring/edge/cycle half — a formula is one expression + a config envelope.

`validate_formula_dsl(expression, config)` returns a structured result:

    {"ok": bool, "errors": [str, ...], "warnings": [str, ...], "shape": "panel"|"series"|"scalar"}

It performs four checks:
  1. WHITELIST   — only allowed operators + data names + literals + arithmetic.
  2. TYPE/SHAPE  — lightweight scalar/series/panel inference catching shape errors
                   (e.g. correlation's 3rd arg must be a scalar window).
  3. ANTI-LOOKAHEAD — every op only reads past/current bars; no operator can see a
                   future index. (Structurally true of the op set; we additionally
                   reject negative windows and `delay`/`returns` with n<=0 which
                   would shift data BACKWARD = look-ahead.)
  4. ECONOMIC SANITY (~5 rules) — catch degenerate alphas the engine would run but
                   that make no economic sense.
  5. MODE        — reject cross-sectional ops (rank/scale) when mode==single_asset.
"""
from __future__ import annotations

import ast
from typing import Any

# ── Operator signatures: name → list of arg "kinds" per position. ──────────────
# kind "x" = a data expression (series/panel); kind "n" = an integer window
# (must be a positive int literal); trailing "?" marks an optional arg.
OP_SIGNATURES: dict[str, list[str]] = {
    # cross-sectional
    "rank": ["x"],
    "scale": ["x", "n?"],          # scale(x, a) — a is a scalar multiplier
    # time-series (carry a window n)
    "delay": ["x", "n"],
    "delta": ["x", "n"],
    "ts_mean": ["x", "n"],
    "ts_std": ["x", "n"],
    "ts_sum": ["x", "n"],
    "ts_rank": ["x", "n"],
    "correlation": ["x", "x", "n"],
    "covariance": ["x", "x", "n"],
    "decay_linear": ["x", "n"],
    "returns": ["x", "n?"],
    "zscore": ["x", "n?"],
    # elementwise
    "sign": ["x"],
    "abs": ["x"],
    "log": ["x"],
}

# Ops that look ACROSS the cross-section — illegal in single_asset mode.
CROSS_SECTIONAL_OPS = {"rank", "scale"}

# Ops that consume the cross-section's z (row-wise) only make sense cross-sectionally
# without an explicit window; tracked for the sanity pass.
DATA_NAMES = {"open", "high", "low", "close", "volume", "vwap", "returns", "funding"}

# Window/lookback args that exceed this are almost certainly a typo (we backtest at
# most a few thousand bars; a 5000-bar rolling window is degenerate).
MAX_WINDOW = 2000
MAX_EXPR_LEN = 500

ALLOWED_NODE_TYPES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Call,
    ast.Compare,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.USub,
    ast.UAdd,
    ast.Gt,
    ast.Lt,
    ast.GtE,
    ast.LtE,
    ast.Eq,
    ast.NotEq,
)


class _Inference:
    """Walks the AST collecting errors and inferring a coarse shape.

    Shapes:  "scalar" (a number literal), "panel" (a data-derived series/panel).
    We do not distinguish series-vs-panel finely — the engine treats both as a
    DataFrame — but we DO require window args to be scalars and data args to be
    panels, which is where real shape bugs live.
    """

    def __init__(self, mode: str):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.mode = mode
        self.used_ops: set[str] = set()
        self.used_names: set[str] = set()
        self.uses_data = False
        self.has_arithmetic = False  # any BinOp/Compare applied to data

    def shape(self, node: ast.AST) -> str:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                self.errors.append(f"unsupported literal: {node.value!r} (only numbers allowed)")
                return "scalar"
            return "scalar"

        if isinstance(node, ast.Name):
            if node.id not in DATA_NAMES:
                self.errors.append(
                    f"unknown name {node.id!r}; allowed data names: {sorted(DATA_NAMES)}"
                )
                return "panel"
            self.used_names.add(node.id)
            self.uses_data = True
            return "panel"

        if isinstance(node, ast.UnaryOp):
            return self.shape(node.operand)

        if isinstance(node, ast.BinOp):
            ls, rs = self.shape(node.left), self.shape(node.right)
            # number ⊕ number = scalar; anything touching a panel = panel
            if ls == "scalar" and rs == "scalar":
                return "scalar"
            self.has_arithmetic = True
            return "panel"

        if isinstance(node, ast.Compare):
            if len(node.ops) != 1:
                self.errors.append("chained comparisons are not supported")
            self.shape(node.left)
            for c in node.comparators:
                self.shape(c)
            self.has_arithmetic = True
            return "panel"

        if isinstance(node, ast.Call):
            return self._call_shape(node)

        self.errors.append(f"unsupported expression node: {type(node).__name__}")
        return "panel"

    def _call_shape(self, node: ast.Call) -> str:
        if not isinstance(node.func, ast.Name):
            self.errors.append("only direct named function calls are allowed")
            return "panel"
        fname = node.func.id
        sig = OP_SIGNATURES.get(fname)
        if sig is None:
            self.errors.append(
                f"unknown operator {fname!r}; allowed: {sorted(OP_SIGNATURES)}"
            )
            return "panel"
        self.used_ops.add(fname)
        if node.keywords:
            self.errors.append(f"{fname}(): keyword arguments are not supported")

        # mode rule — cross-sectional ops illegal in single_asset
        if self.mode == "single_asset" and fname in CROSS_SECTIONAL_OPS:
            self.errors.append(
                f"{fname}() is a cross-sectional operator and cannot be used in "
                f"single_asset mode (it needs a cross-section of symbols)"
            )

        # arity
        required = [k for k in sig if not k.endswith("?")]
        n_args = len(node.args)
        if n_args < len(required) or n_args > len(sig):
            self.errors.append(
                f"{fname}() expects {len(required)}–{len(sig)} arg(s), got {n_args}"
            )

        # per-arg shape + window checks
        for i, arg in enumerate(node.args):
            if i >= len(sig):
                break
            kind = sig[i].rstrip("?")
            ashape = self.shape(arg)
            if kind == "n":
                self._check_window(fname, i, arg, ashape)
            elif kind == "x" and ashape == "scalar":
                self.errors.append(
                    f"{fname}() arg {i + 1} must be a data expression, got a constant"
                )
        return "panel"

    def _check_window(self, fname: str, i: int, arg: ast.AST, ashape: str) -> None:
        # window must be a positive integer literal (no look-ahead, no negative shift)
        val: Any = None
        if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)) and not isinstance(arg.value, bool):
            val = arg.value
        elif isinstance(arg, ast.UnaryOp) and isinstance(arg.op, ast.USub) and isinstance(arg.operand, ast.Constant):
            val = -arg.operand.value
        else:
            self.errors.append(
                f"{fname}() window/lookback (arg {i + 1}) must be a numeric literal"
            )
            return
        if val != int(val):
            self.warnings.append(f"{fname}() window {val} is non-integer; it will be truncated")
        if val <= 0:
            self.errors.append(
                f"{fname}() window/lookback must be > 0 (got {val}); a non-positive "
                f"shift would read FUTURE bars (look-ahead)"
            )
        elif val > MAX_WINDOW:
            self.errors.append(
                f"{fname}() window {val} exceeds max {MAX_WINDOW} — almost certainly a typo"
            )


def _economic_sanity(inf: _Inference, expression: str) -> None:
    """~5 economic-sanity rules — degenerate alphas the engine would run but
    that carry no economic content."""
    expr = expression.strip()

    # 1. must reference at least one data name (a pure-constant "alpha" is meaningless)
    if not inf.uses_data:
        inf.errors.append(
            "expression references no market data — an alpha must use at least one "
            f"of {sorted(DATA_NAMES)}"
        )

    # 2. must contain at least one transform (a raw `close` is buy-everything, not
    #    an alpha). Arithmetic combining data counts as a transform (Alpha101 #101).
    if not inf.used_ops and not inf.has_arithmetic and inf.uses_data:
        inf.warnings.append(
            "expression is a raw data series with no transform — this is closer to "
            "buy-and-hold than an alpha signal"
        )

    # 3. `volume` alone (no price, no rank/transform shaping into a signal) is a
    #    magnitude, not a directional alpha.
    if inf.used_names == {"volume"} and not (inf.used_ops & {"rank", "sign", "zscore", "ts_rank"}):
        inf.warnings.append(
            "a bare `volume` magnitude is not directional — wrap it in rank/zscore/sign"
        )

    # 4. funding referenced but only legal as a carry signal in a neutral book;
    #    flag if used in single_asset (funding is a cross-sectional carry edge).
    if "funding" in inf.used_names and inf.mode == "single_asset":
        inf.warnings.append(
            "`funding` is a carry signal best harvested cross-sectionally; in "
            "single_asset mode it only times one name's funding regime"
        )

    # 5. trivially-constant signals: an expression that is JUST a comparison to a
    #    constant with no spread (e.g. `close > close`) collapses to all-0/all-1.
    if expr in {"close > close", "close < close", "close - close", "close / close"}:
        inf.errors.append("expression is trivially constant (no signal)")


def validate_formula_dsl(expression: str, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate a formula expression + config. Returns {ok, errors, warnings, shape}."""
    config = config or {}
    mode = config.get("mode", "cross_sectional")
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(expression, str) or not expression.strip():
        return {"ok": False, "errors": ["expression is empty"], "warnings": [], "shape": None}
    if len(expression) > MAX_EXPR_LEN:
        return {
            "ok": False,
            "errors": [f"expression exceeds {MAX_EXPR_LEN} characters"],
            "warnings": [],
            "shape": None,
        }

    # config envelope sanity
    if mode not in {"cross_sectional", "single_asset"}:
        errors.append(f"config.mode must be 'cross_sectional' or 'single_asset', got {mode!r}")
    has_symbols = bool(config.get("symbols"))
    has_universe = bool(config.get("universe"))
    if has_symbols == has_universe:
        errors.append("config must provide EXACTLY ONE of `symbols` or `universe`")
    if mode == "single_asset" and has_symbols and len(config["symbols"]) != 1:
        errors.append("single_asset mode requires exactly one symbol")

    # parse + whitelist walk
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        return {"ok": False, "errors": [f"syntax error: {e}"], "warnings": warnings, "shape": None}

    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED_NODE_TYPES):
            errors.append(f"disallowed syntax: {type(node).__name__}")

    inf = _Inference(mode)
    shape = inf.shape(tree.body)

    # a top-level scalar expression is not a per-bar signal
    if shape == "scalar":
        inf.errors.append("expression evaluates to a constant — it carries no per-bar signal")

    _economic_sanity(inf, expression)

    # merge config-level errors with the inference walk's errors/warnings
    errors.extend(inf.errors)
    warnings.extend(inf.warnings)

    # de-dup while preserving order
    seen: set[str] = set()
    errors = [e for e in errors if not (e in seen or seen.add(e))]
    seen.clear()
    warnings = [w for w in warnings if not (w in seen or seen.add(w))]

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "shape": shape}
