from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from harness_core.compiler.validator import validate_graph
from harness_core.pine_importer.custom_emit import _udf_prelude, emit_custom_for_assign
from harness_core.pine_importer.mapping_table import MappingResult, lookup_pattern
from harness_core.pine_importer.rules import conditions as _conditions  # noqa: F401
from harness_core.pine_importer.rules import indicators as _indicators  # noqa: F401
from harness_core.pine_importer.rules import signals as _signals  # noqa: F401
from harness_core.pine_importer.rules.inputs import lift_input
from harness_core.pine_importer.rules.mtf import classify_request_security
from harness_core.pine_parser.resolver import collect_decls


# Pine built-ins that ``free_vars`` should treat as already-bound when
# spilling an expression into a pine-custom node. Anything not in this set
# AND not previously declared becomes an input on the custom node.
BUILTIN_REFS = {
    "close", "open", "high", "low", "volume",
    "hl2", "hlc3", "ohlc4",
    "ta", "math", "str", "color", "table", "label", "line", "box",
    "syminfo", "barstate", "timeframe", "bar_index", "time", "timenow",
    "strategy", "input", "request", "alert",
    "true", "false", "na", "nz", "fixnan",
}
from harness_core.pine_parser.ast_nodes import (
    Assign,
    BinaryOp,
    Call,
    ForLoop,
    FuncDef,
    Ident,
    IfExpr,
    Index,
    Literal,
    MemberAccess,
    Node,
    Program,
    Switch,
    Ternary,
    UnaryOp,
    VarDecl,
    WhileLoop,
)
from harness_core.pine_parser.lexer import tokenize
from harness_core.pine_parser.parser import Parser


@dataclass
class ImportSummary:
    n_standard: int = 0
    n_custom: int = 0
    reasons: list[str] = field(default_factory=list)
    tunable_params: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    # Parsed kwargs from the Pine ``strategy(...)`` / ``indicator(...)`` call.
    # The backtest panel and runner consume these to pre-fill capital,
    # commission, and execution-mode settings that don't live in any graph
    # node but materially affect the backtest's headline numbers.
    strategy_props: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_standard": self.n_standard,
            "n_custom": self.n_custom,
            "reasons": self.reasons,
            "tunable_params": self.tunable_params,
            "rejected": self.rejected,
            "strategy_props": self.strategy_props,
        }


@dataclass(frozen=True)
class Ref:
    node_id: str
    handle: str
    data_type: str


@dataclass(frozen=True)
class ExitBracket:
    direction: str | None
    stop: Node | None = None
    limit: Node | None = None
    profit: Node | None = None
    loss: Node | None = None
    trail_points: Node | None = None
    trail_offset: Node | None = None
    line: int = 0


NORMALIZED_TYPES = {
    "indicator-sma": "sma",
    "indicator-ema": "ema",
    "indicator-rsi": "rsi",
    "indicator-bb": "bollinger-bands",
    "indicator-atr": "atr",
    "indicator-macd": "macd",
    "indicator-stoch": "stochastic",
    "indicator-adx": "adx",
    "indicator-vwap": "vwap",
    "indicator-obv": "obv",
    "indicator-supertrend": "supertrend",
    "indicator-rma": "rma",
    "indicator-wma": "wma",
    "indicator-vwma": "vwma",
    "indicator-hma": "hma",
    "indicator-dema": "dema",
    "indicator-tema": "tema",
    "indicator-cci": "cci",
    "indicator-mfi": "mfi",
    "indicator-williams-r": "williams-r",
    "indicator-roc": "roc",
    "indicator-momentum": "momentum",
    "condition-crossover": "crossover",
    "condition-crossunder": "crossover",
    "condition-cross": "crossover",
    "signal-entry-long": "entry-long",
    "signal-entry-short": "entry-short",
    "signal-exit": "exit-long",
}

OUTPUT_HANDLES = {
    "constant-value": ("value", "scalar"),
    "sma": ("sma", "scalar"),
    "ema": ("ema", "scalar"),
    "rsi": ("rsi", "scalar"),
    "bollinger-bands": ("middle", "scalar"),
    "atr": ("atr", "scalar"),
    "macd": ("macd_line", "scalar"),
    "stochastic": ("k", "scalar"),
    "adx": ("adx", "scalar"),
    "vwap": ("vwap", "scalar"),
    "obv": ("obv", "scalar"),
    "supertrend": ("direction", "boolean"),
    "rma": ("rma", "scalar"),
    "wma": ("wma", "scalar"),
    "vwma": ("vwma", "scalar"),
    "hma": ("hma", "scalar"),
    "dema": ("dema", "scalar"),
    "tema": ("tema", "scalar"),
    "cci": ("cci", "scalar"),
    "mfi": ("mfi", "scalar"),
    "williams-r": ("williams_r", "scalar"),
    "roc": ("roc", "scalar"),
    "momentum": ("momentum", "scalar"),
    "crossover": ("signal", "boolean"),
    "compare": ("signal", "boolean"),
    "and-gate": ("result", "boolean"),
    "or-gate": ("result", "boolean"),
    "not-gate": ("inverted", "boolean"),
    "entry-long": ("signal", "signal"),
    "entry-short": ("signal", "signal"),
    "exit-long": ("signal", "signal"),
    "exit-short": ("signal", "signal"),
}

BUILTIN_SERIES = {"open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4"}


# Indicator node types that consume OHLCV bars but whose Pine API has no
# explicit ``source`` argument. The single-feed engine paths over these by
# falling back to the master feed when no source edge exists — but that
# silently mis-routes them to the chart-TF feed inside an MTF lift. When
# emitted under ``_emit_request_security``, force a synthetic ``close``
# source so the compiler binds them to the side feed.
_MTF_IMPLICIT_SOURCE_TYPES = {"atr", "adx", "supertrend", "williams-r", "stochastic"}


# Pine encodes timeframes as raw minute counts (`"60"` = 1h, `"240"` = 4h)
# or single-letter aliases (`"D"`, `"W"`, `"M"`). The Kvants backtest engine
# only understands the canonical Kvants strings (`"1h"`, `"4h"`, `"1d"`).
# A side ``price-feed`` carrying a raw Pine TF causes the engine to throw
# ``KeyError: '60'`` when it tries to look up bar-minutes in
# ``TIMEFRAME_MINUTES``. Normalize at the importer layer so the graph is
# always engine-compatible.
def _pine_tf_to_canonical(pine_tf: str) -> str:
    raw = str(pine_tf).strip()
    if not raw:
        return raw
    lower = raw.lower()
    direct = {
        "d": "1d", "1d": "1d",
        "w": "1w", "1w": "1w",
        "m": "1mo", "1m": "1m",  # ambiguity: "M" = monthly in Pine, but "1m" already means 1-minute in Kvants
    }
    if lower in direct and lower != "1m":
        # "1m" is canonical-as-is (1 minute); fall through to numeric path
        return direct[lower]
    if raw.isdigit():
        minutes = int(raw)
        # Kvants canonical labels (see harness_core.engine.data_loader.TIMEFRAME_MINUTES)
        m_to_label = {
            1: "1m", 3: "3m", 5: "5m", 10: "10m", 15: "15m", 30: "30m",
            60: "1h", 120: "2h", 240: "4h", 360: "6h", 480: "8h", 720: "12h",
            1440: "1d", 4320: "3d", 10080: "1w",
        }
        if minutes in m_to_label:
            return m_to_label[minutes]
        if minutes < 60:
            return f"{minutes}m"
        if minutes % 60 == 0 and minutes < 1440:
            return f"{minutes // 60}h"
        if minutes % 1440 == 0:
            return f"{minutes // 1440}d"
        return f"{minutes}m"
    return lower


def import_pine_to_graph(
    pine_script: str,
    *,
    asset: str = "BTC/USDT:USDT",
    timeframe: str | None = None,
    exchange: str = "okx",
) -> tuple[dict[str, Any], ImportSummary]:
    prog = Parser(tokenize(pine_script)).parse_program()
    if timeframe is None:
        # Priority order:
        #   1. Explicit hint in Pine comments or strategy/indicator name —
        #      e.g. ``// USE THIS ON: 15-minute timeframe`` or
        #      ``strategy("BTC 15m Mean-Rev …")``. Pine v6 has no formal
        #      "this script is for TF X" property, but authors overwhelmingly
        #      state it in the header comment or the script name.
        #   2. ``request.security`` presence → 1m (MTF crypto execution TF).
        #   3. Legacy fallback → 1h.
        hinted = _infer_tf_from_text(_extract_tf_hint_text(pine_script))
        timeframe = hinted if hinted is not None else _infer_chart_timeframe(prog)
    builder = _GraphBuilder(asset=asset, timeframe=timeframe, exchange=exchange)
    graph = builder.build(prog)
    validate_graph(graph)
    return graph, builder.summary


_CANONICAL_TFS = {
    "1m", "3m", "5m", "10m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w",
}

_TF_HINT_NAME_RE = re.compile(r"\b(?:strategy|indicator)\s*\(\s*\"([^\"]+)\"")
_TF_HINT_COMMENT_RE = re.compile(r"//(.*)$", re.MULTILINE)
# Match standalone "Nm" / "Nh" / "Nd" / "Nw" tokens and longer forms like
# "15-minute" / "1 hour" / "daily". The negative lookbehind prevents
# matching "5m" inside "1.5m" / "0.5h" decimal numbers.
_TF_NUMERIC_RE = re.compile(
    r"(?<![.\d])\b(\d+)\s*[-\s]?\s*("
    r"m(?:in(?:ute)?s?)?|"
    r"h(?:r|our)?s?|"
    r"d(?:ay)?s?|"
    r"w(?:k|eek)?s?"
    r")\b",
    re.IGNORECASE,
)
_TF_KEYWORD_RE = re.compile(r"\b(daily|hourly|weekly)\b", re.IGNORECASE)
_TF_KEYWORD_MAP = {"daily": "1d", "hourly": "1h", "weekly": "1w"}


def _extract_tf_hint_text(pine_script: str) -> str:
    """Concatenate Pine comments and the strategy/indicator name string.

    These are the two text surfaces where Pine authors conventionally
    state the intended chart timeframe — Pine v6 itself has no formal
    "designed-for-TF" property on ``strategy(...)``.
    """
    chunks: list[str] = [m.group(1) for m in _TF_HINT_COMMENT_RE.finditer(pine_script)]
    name_match = _TF_HINT_NAME_RE.search(pine_script)
    if name_match:
        chunks.append(name_match.group(1))
    return "\n".join(chunks)


def _infer_tf_from_text(text: str) -> str | None:
    """Return a canonical Kvants TF (``"15m"``, ``"1h"``, …) inferred from
    free-text TF mentions, or ``None`` if no clear hint is found.

    Examples that produce hits:
        "USE THIS ON: BTCUSDT, 15-minute timeframe ONLY"  → "15m"
        "BTC 15m Mean-Rev (curve-fit)"                    → "15m"
        "BTC 1m via 1h signals"                           → "1m" (first match wins)
        "Daily mean-reversion strategy"                   → "1d"
    """
    if not text:
        return None
    keyword = _TF_KEYWORD_RE.search(text)
    numeric = _TF_NUMERIC_RE.search(text)
    if keyword and (not numeric or keyword.start() < numeric.start()):
        return _TF_KEYWORD_MAP[keyword.group(1).lower()]
    if not numeric:
        return None
    n = int(numeric.group(1))
    unit = numeric.group(2)[0].lower()  # "m" / "h" / "d" / "w"
    canonical = _pine_tf_to_canonical(f"{n}{unit}" if unit != "m" else str(n))
    return canonical if canonical in _CANONICAL_TFS else None


def _collect_input_defaults(prog: Program) -> dict[str, Any]:
    """Pre-scan ``X = input.*(...)`` assignments and return ``{var: default}``.

    Used to resolve ``request.security(syminfo.tickerid, sigTF, ...)`` where
    the TF arg is an Ident referencing ``sigTF = input.timeframe("60", ...)``.
    """
    defaults: dict[str, Any] = {}
    for stmt in prog.stmts:
        target: str | None = None
        value: Node | None = None
        if isinstance(stmt, Assign):
            target, value = stmt.target, stmt.value
        elif isinstance(stmt, VarDecl):
            target, value = stmt.name, stmt.value
        if target is None or value is None:
            continue
        if (
            isinstance(value, Call)
            and isinstance(value.callee, MemberAccess)
            and isinstance(value.callee.obj, Ident)
            and value.callee.obj.name == "input"
            and value.args
            and isinstance(value.args[0], Literal)
        ):
            defaults[target] = value.args[0].value
    return defaults


def _infer_chart_timeframe(prog: Program) -> str:
    """Infer the chart-execution timeframe from the Pine script.

    Pine v6 ``strategy(...)`` declarations do not bind a script to a timeframe —
    that's a chart-side decision. But MTF scripts that pull confirmations via
    ``request.security(syminfo.tickerid, "60", ...)`` almost always execute on
    a *lower* TF than the signal TF. If any MTF call resolves to a concrete TF
    (literal or input-default), default the chart feed to ``"1m"`` (the
    canonical crypto execution TF) rather than collapsing chart-TF and
    signal-TF onto the same value. With no MTF hint, fall back to ``"1h"`` to
    preserve the historical default.
    """
    input_defaults = _collect_input_defaults(prog)

    def resolve_tf(arg: Node) -> str | None:
        if isinstance(arg, Literal) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, Ident):
            default = input_defaults.get(arg.name)
            if isinstance(default, str):
                return default
        return None

    found = [False]

    def walk(node: Node | None) -> None:
        if node is None or found[0]:
            return
        if (
            isinstance(node, Call)
            and isinstance(node.callee, MemberAccess)
            and isinstance(node.callee.obj, Ident)
            and node.callee.obj.name == "request"
            and node.callee.member == "security"
            and len(node.args) >= 2
            and resolve_tf(node.args[1]) is not None
        ):
            found[0] = True
            return
        for attr in ("left", "right", "operand", "callee", "cond", "then", "other", "target", "index", "value"):
            child = getattr(node, attr, None)
            if isinstance(child, list):
                for item in child:
                    if isinstance(item, Node):
                        walk(item)
            elif isinstance(child, Node):
                walk(child)
        if isinstance(node, Call):
            for arg in node.args:
                walk(arg)
            for arg in node.kwargs.values():
                walk(arg)

    for stmt in prog.stmts:
        walk(stmt)
        if found[0]:
            return "1m"
    return "1h"


class _GraphBuilder:
    def __init__(self, *, asset: str, timeframe: str, exchange: str):
        self.summary = ImportSummary()
        self.nodes: list[dict[str, Any]] = []
        self.edges: list[dict[str, Any]] = []
        self.var_refs: dict[str, Ref] = {}
        self.input_defs: dict[str, dict[str, Any]] = {}
        self.user_fns: dict[str, FuncDef] = {}
        self.live_vars: set[str] | None = None
        self._var_decl_nodes: dict[str, VarDecl] = {}
        self._entry_id_directions: dict[str, str] = {}
        self._exit_brackets: list[ExitBracket] = []
        self._rejected_messages: set[str] = set()
        self._seq = 0
        self._primary_asset = asset
        self._primary_exchange = exchange
        self._mtf_feed_count = 0
        self._mtf_feed_by_tf: dict[str, str] = {}
        self._mtf_emit_depth = 0
        self._custom_cse_cache: dict[tuple[Any, ...], Ref] = {}
        self.feed_id = self._add_node(
            "price-feed",
            {"asset": asset, "timeframe": timeframe, "exchange": exchange},
            x=0,
            y=0,
        )

    def build(self, prog: Program) -> dict[str, Any]:
        # Resolve program-level FuncDefs once so they can be inlined into
        # any pine-custom snippet that calls them.
        self.user_fns = collect_decls(prog).functions
        self._entry_id_directions = self._collect_entry_id_directions(prog)
        self._exit_brackets = self._collect_exit_brackets(prog)
        self._collect_pine_action_support(prog)
        self.live_vars = self._collect_live_vars(prog)
        # Parse the ``strategy(...)`` / ``indicator(...)`` declaration BEFORE
        # emitting any statements so its kwargs are available when
        # ``_add_execution_chain`` builds the sizing node — without this the
        # sizing percent stays at the importer's hardcoded ``2`` and a Pine
        # script declaring ``default_qty_value=95`` would silently trade at
        # 1/47 the intended size.
        self._strategy_props = self._collect_strategy_props(prog)
        self.summary.strategy_props = dict(self._strategy_props)
        entry_refs: list[Ref] = []
        for stmt in prog.stmts:
            ref = self._emit_stmt(stmt)
            if ref and ref.data_type == "signal":
                entry_refs.append(ref)
        if entry_refs:
            self._add_execution_chain(entry_refs[0])
        graph = {"schema_version": "1.0.0", "nodes": self.nodes, "edges": self.edges}
        return graph

    def _collect_strategy_props(self, prog: Program) -> dict[str, Any]:
        """Extract Pine ``strategy(...)`` declaration kwargs that affect the
        backtest but don't live in any graph node.

        Pine encodes these as positional or keyword args on the top-level
        ``strategy(...)`` call. They control capital, commission, sizing
        defaults, pyramiding, and order-fill timing — every one of which
        moves the headline return / win-rate numbers.
        """
        # Pre-scan input.* defaults so kwargs like
        # ``default_qty_value=size`` where ``size = input.float(...)`` can be
        # resolved without depending on emission order.
        input_defaults = _collect_input_defaults(prog)
        props: dict[str, Any] = {}
        for stmt in prog.stmts:
            if not (isinstance(stmt, Call) and self._call_name(stmt) in {"strategy", "indicator"}):
                continue
            kwargs = stmt.kwargs
            if stmt.args and isinstance(stmt.args[0], Literal) and isinstance(stmt.args[0].value, str):
                props["title"] = stmt.args[0].value
            for key in (
                "initial_capital",
                "default_qty_type",
                "default_qty_value",
                "commission_type",
                "commission_value",
                "pyramiding",
                "process_orders_on_close",
                "slippage",
                "currency",
                "overlay",
            ):
                if key in kwargs:
                    value = self._strategy_kwarg_value(kwargs[key], input_defaults)
                    if value is not None:
                        props[key] = value
            break
        return props

    def _strategy_kwarg_value(self, expr: Node, input_defaults: dict[str, Any]) -> Any:
        """Resolve a ``strategy(...)`` kwarg to a JSON-serialisable scalar.

        Pine writes literal numbers, booleans, strings, and member-access
        constants (e.g. ``strategy.percent_of_equity``,
        ``strategy.commission.percent``). Idents that point at lifted inputs
        resolve to the input's default value.
        """
        if isinstance(expr, Literal):
            return expr.value
        if isinstance(expr, UnaryOp) and expr.op == "-" and isinstance(expr.operand, Literal):
            v = expr.operand.value
            return -v if isinstance(v, (int, float)) else None
        if isinstance(expr, MemberAccess):
            return self._source(expr)  # e.g. "strategy.percent_of_equity"
        if isinstance(expr, Ident) and expr.name in input_defaults:
            return input_defaults[expr.name]
        return None

    def _iter_nodes(self, node: Node | None):
        if node is None:
            return
        yield node
        if isinstance(node, Program):
            for stmt in node.stmts:
                yield from self._iter_nodes(stmt)
        elif isinstance(node, (Assign, VarDecl)):
            yield from self._iter_nodes(node.value)
        elif isinstance(node, BinaryOp):
            yield from self._iter_nodes(node.left)
            yield from self._iter_nodes(node.right)
        elif isinstance(node, UnaryOp):
            yield from self._iter_nodes(node.operand)
        elif isinstance(node, Call):
            yield from self._iter_nodes(node.callee)
            for arg in node.args:
                yield from self._iter_nodes(arg)
            for arg in node.kwargs.values():
                yield from self._iter_nodes(arg)
        elif isinstance(node, MemberAccess):
            yield from self._iter_nodes(node.obj)
        elif isinstance(node, Index):
            yield from self._iter_nodes(node.target)
            yield from self._iter_nodes(node.index)
        elif isinstance(node, Ternary):
            yield from self._iter_nodes(node.cond)
            yield from self._iter_nodes(node.then)
            yield from self._iter_nodes(node.other)
        elif isinstance(node, IfExpr):
            yield from self._iter_nodes(node.cond)
            for stmt in node.then:
                yield from self._iter_nodes(stmt)
            for stmt in node.other:
                yield from self._iter_nodes(stmt)
        elif isinstance(node, ForLoop):
            yield from self._iter_nodes(node.start)
            yield from self._iter_nodes(node.end)
            for stmt in node.body:
                yield from self._iter_nodes(stmt)
        elif isinstance(node, WhileLoop):
            yield from self._iter_nodes(node.cond)
            for stmt in node.body:
                yield from self._iter_nodes(stmt)
        elif isinstance(node, Switch):
            yield from self._iter_nodes(node.value)
            for case in node.cases:
                yield from self._iter_nodes(case.pattern)
                yield from self._iter_nodes(case.body)
            yield from self._iter_nodes(node.default)
        elif isinstance(node, FuncDef):
            for stmt in node.body:
                yield from self._iter_nodes(stmt)

    def _literal_str(self, expr: Node | None) -> str | None:
        return str(expr.value) if isinstance(expr, Literal) and expr.value is not None else None

    def _call_direction_arg(self, call: Call) -> str | None:
        if len(call.args) < 2:
            return None
        arg = call.args[1]
        if isinstance(arg, MemberAccess) and isinstance(arg.obj, Ident):
            if arg.obj.name == "strategy" and arg.member in {"long", "short"}:
                return arg.member
        return None

    def _collect_entry_id_directions(self, prog: Program) -> dict[str, str]:
        directions: dict[str, str] = {}
        for node in self._iter_nodes(prog):
            if not isinstance(node, Call) or self._call_name(node) not in {"strategy.entry", "strategy.order"}:
                continue
            entry_id = self._literal_str(node.args[0] if node.args else None)
            direction = self._call_direction_arg(node)
            if entry_id and direction in {"long", "short"}:
                directions[entry_id] = direction
        return directions

    def _collect_exit_brackets(self, prog: Program) -> list[ExitBracket]:
        brackets: list[ExitBracket] = []
        for node in self._iter_nodes(prog):
            if not isinstance(node, Call) or self._call_name(node) != "strategy.exit":
                continue
            stop = node.kwargs.get("stop")
            limit = node.kwargs.get("limit")
            profit = node.kwargs.get("profit")
            loss = node.kwargs.get("loss")
            trail_points = node.kwargs.get("trail_points")
            trail_offset = node.kwargs.get("trail_offset")
            if (
                stop is None
                and limit is None
                and profit is None
                and loss is None
                and trail_points is None
                and trail_offset is None
            ):
                continue
            brackets.append(
                ExitBracket(
                    direction=self._strategy_exit_direction(node),
                    stop=stop,
                    limit=limit,
                    profit=profit,
                    loss=loss,
                    trail_points=trail_points,
                    trail_offset=trail_offset,
                    line=node.line,
                )
            )
        return brackets

    def _reject_once(self, message: str) -> None:
        if message in self._rejected_messages:
            return
        self._rejected_messages.add(message)
        self.summary.rejected.append(message)

    def _collect_pine_action_support(self, prog: Program) -> None:
        """Surface Pine order actions the importer/backtest cannot model fully.

        The graph can still be imported when there is a safe partial mapping,
        but the summary must say exactly what semantics were dropped. Silent
        degradation is worse than a rejected import for trading code.
        """
        for node in self._iter_nodes(prog):
            if not isinstance(node, Call):
                continue
            name = self._call_name(node)
            line = node.line
            if name == "strategy.entry":
                ignored = sorted(
                    k for k in node.kwargs
                    if k not in {
                        "when", "qty", "limit", "stop",
                        "comment", "alert_message", "disable_alert",
                    }
                )
                # Positional arg #3 is qty. Later positional args are ambiguous
                # order fields, so they are still reported.
                if ignored or len(node.args) > 3:
                    self._reject_once(
                        f"line {line}: strategy.entry is partially supported; "
                        "id/direction/trigger/qty/limit/stop are mapped to "
                        "Nautilus order objects, but some Pine-specific fields "
                        f"are ignored ({', '.join(ignored) or 'positional order args'})."
                    )
                if any(k in node.kwargs for k in {"qty", "limit", "stop"}) or len(node.args) >= 3:
                    self.summary.reasons.append(
                        f"line {line}: strategy.entry qty/limit/stop imported as Nautilus order intent"
                    )
            elif name == "strategy.close":
                ignored = sorted(
                    k for k in node.kwargs
                    if k not in {"when", "qty", "qty_percent", "immediately", "comment", "alert_message", "disable_alert"}
                )
                if ignored or len(node.args) > 1:
                    self._reject_once(
                        f"line {line}: strategy.close is partially supported; "
                        "backtest maps the close trigger and qty when present, "
                        "but qty_percent/immediate close timing is approximated "
                        f"({', '.join(ignored) or 'positional close args'})."
                    )
            elif name == "strategy.exit":
                supported = sorted(
                    k for k in node.kwargs
                    if k in {"stop", "limit", "profit", "loss", "trail_points", "trail_offset"}
                )
                unsupported_fields = {
                    "qty", "qty_percent", "trail_price", "oca_name",
                }
                unsupported = sorted(k for k in node.kwargs if k in unsupported_fields)
                if unsupported or len(node.args) > 2:
                    self._reject_once(
                        f"line {line}: strategy.exit is partially supported; "
                        "stop=/limit=/profit=/loss=/trail_* exits are imported, "
                        "but Pine partial/OCA fields are not converted into "
                        f"Nautilus risk nodes ({', '.join(unsupported) or 'positional exit args'})."
                    )
                if supported:
                    self.summary.reasons.append(
                        f"line {line}: strategy.exit {', '.join(supported)} imported as Nautilus risk intent"
                    )
            elif name == "strategy.close_all":
                self.summary.reasons.append(
                    f"line {line}: strategy.close_all imported as Nautilus close_all_positions action"
                )
            elif name == "strategy.order":
                ignored = sorted(
                    k for k in node.kwargs
                    if k not in {"when", "qty", "limit", "stop", "comment", "alert_message", "disable_alert"}
                )
                if ignored or len(node.args) > 3:
                    self._reject_once(
                        f"line {line}: strategy.order is partially supported; "
                        "id/direction/trigger/qty/limit/stop are mapped to "
                        "Nautilus order objects, but some Pine-specific fields "
                        f"are ignored ({', '.join(ignored) or 'positional order args'})."
                    )
                self.summary.reasons.append(
                    f"line {line}: strategy.order imported as Nautilus basic order intent"
                )
            elif name in {"strategy.cancel", "strategy.cancel_all"}:
                self.summary.reasons.append(
                    f"line {line}: {name} imported as Nautilus pending-order cancellation action"
                )
            elif name.startswith("strategy.risk."):
                self._reject_once(
                    f"line {line}: {name} is not imported; configure equivalent canvas risk nodes "
                    "(max-drawdown-limit, max-positions, max-exposure) explicitly."
                )

    def _emit_stmt(self, stmt: Node) -> Ref | None:
        if isinstance(stmt, Assign):
            if not self._is_live_target(stmt.target):
                return None
            if self._is_visual_call(stmt.value):
                return None
            if self._is_input_call(stmt.value):
                self._lift_input(stmt.target, stmt.value)  # type: ignore[arg-type]
                return None
            if (stmt.is_walrus
                    and stmt.target in self._var_decl_nodes
                    and stmt.target in self._free_idents(stmt.value)):
                ref = self._emit_stateful_accumulator(stmt)
                if ref:
                    self.var_refs[stmt.target] = ref
                    return ref
            ref = self._emit_expr(stmt.value, name_hint=stmt.target)
            if ref:
                self.var_refs[stmt.target] = ref
            return ref
        if isinstance(stmt, VarDecl):
            if not self._is_live_target(stmt.name):
                return None
            if self._is_visual_call(stmt.value):
                return None
            if self._is_input_call(stmt.value):
                self._lift_input(stmt.name, stmt.value)  # type: ignore[arg-type]
                return None
            self._var_decl_nodes[stmt.name] = stmt
            ref = self._emit_expr(stmt.value, name_hint=stmt.name)
            if ref:
                self.var_refs[stmt.name] = ref
            return ref
        if isinstance(stmt, Call):
            return self._emit_call(stmt, name_hint=None)
        if isinstance(stmt, IfExpr):
            if not self._if_has_live_effect(stmt):
                return None
            return self._emit_if(stmt, parent_gate=None)
        return None

    def _emit_if(self, stmt: IfExpr, *, parent_gate: Node | None) -> Ref | None:
        gate = self._combine_gate(parent_gate, stmt.cond)
        refs: list[Ref] = []
        for inner in stmt.then:
            ref = self._emit_nested_stmt(inner, gate=gate)
            if ref:
                refs.append(ref)
        for inner in stmt.other:
            if isinstance(inner, IfExpr):
                ref = self._emit_if(inner, parent_gate=parent_gate)
                if ref:
                    refs.append(ref)
            else:
                ref = self._emit_nested_stmt(inner, gate=parent_gate)
                if ref:
                    refs.append(ref)
        return next((ref for ref in refs if ref.data_type == "signal"), refs[0] if refs else None)

    def _emit_nested_stmt(self, stmt: Node, *, gate: Node | None) -> Ref | None:
        if isinstance(stmt, Call):
            return self._emit_call(stmt, name_hint=None, gate=gate)
        if isinstance(stmt, IfExpr):
            if not self._if_has_live_effect(stmt):
                return None
            return self._emit_if(stmt, parent_gate=gate)
        return self._emit_stmt(stmt)

    def _if_has_live_effect(self, stmt: IfExpr) -> bool:
        for inner in list(stmt.then) + list(stmt.other):
            if isinstance(inner, (Assign, VarDecl)):
                target = inner.target if isinstance(inner, Assign) else inner.name
                if self._is_live_target(target):
                    return True
            elif isinstance(inner, Call):
                name = self._call_name(inner)
                if (
                    name in {
                        "strategy.entry", "strategy.close", "strategy.exit",
                        "strategy.close_all", "strategy.order", "strategy.cancel",
                        "strategy.cancel_all", "alert", "alertcondition",
                    }
                    or name.startswith("strategy.risk.")
                ):
                    return True
            elif isinstance(inner, IfExpr) and self._if_has_live_effect(inner):
                return True
        return False

    def _is_live_target(self, target: str) -> bool:
        if self.live_vars is None:
            return True
        root = target.split(".", 1)[0]
        return root in self.live_vars

    def _collect_live_vars(self, prog: Program) -> set[str] | None:
        decls: dict[str, Node | None] = {}
        required: set[str] = set()
        saw_trade_trigger = False

        def note_required(expr: Node | None) -> None:
            if expr is not None:
                required.update(self._free_idents(expr))

        def walk(stmts: list[Node], gate: Node | None = None) -> None:
            for stmt in stmts:
                if isinstance(stmt, (Assign, VarDecl)):
                    target = stmt.target if isinstance(stmt, Assign) else stmt.name
                    if not self._is_visual_call(stmt.value):
                        root = target.split(".", 1)[0]
                        decls[root] = None if self._is_input_call(stmt.value) else (self._combine_gate(gate, stmt.value) or stmt.value)
                    continue
                if isinstance(stmt, IfExpr):
                    then_gate = self._combine_gate(gate, stmt.cond)
                    walk(stmt.then, then_gate)
                    for other in stmt.other:
                        if isinstance(other, IfExpr):
                            walk([other], gate)
                        else:
                            walk([other], gate)
                    continue
                if isinstance(stmt, Call):
                    name = self._call_name(stmt)
                    if name in {"strategy.entry", "strategy.order", "strategy.close", "strategy.exit"}:
                        saw_trade_trigger = True
                        note_required(self._combine_gate(gate, stmt.kwargs.get("when")))
                        if name in {"strategy.entry", "strategy.order"}:
                            if len(stmt.args) >= 3:
                                note_required(stmt.args[2])
                            note_required(stmt.kwargs.get("qty"))
                            note_required(stmt.kwargs.get("limit"))
                            note_required(stmt.kwargs.get("stop"))
                        elif name == "strategy.close":
                            note_required(stmt.kwargs.get("qty"))
                        elif name == "strategy.exit":
                            note_required(stmt.kwargs.get("stop"))
                            note_required(stmt.kwargs.get("limit"))
                            note_required(stmt.kwargs.get("profit"))
                            note_required(stmt.kwargs.get("loss"))
                            note_required(stmt.kwargs.get("trail_points"))
                            note_required(stmt.kwargs.get("trail_offset"))
                    elif name in {"strategy.close_all", "strategy.cancel", "strategy.cancel_all"} or name.startswith("strategy.risk."):
                        saw_trade_trigger = True
                        note_required(gate)
                    elif name == "alert":
                        if gate is not None and self._infer_alert_direction(stmt, gate) is not None:
                            saw_trade_trigger = True
                            note_required(gate)
                    elif name == "alertcondition" and stmt.args:
                        alert_gate = self._combine_gate(gate, stmt.args[0])
                        if alert_gate is not None and self._infer_alert_direction(stmt, alert_gate) is not None:
                            saw_trade_trigger = True
                            note_required(alert_gate)

        walk(prog.stmts)
        if not required:
            return set() if saw_trade_trigger else None

        live: set[str] = set()
        queue = list(required)
        while queue:
            name = queue.pop()
            root = name.split(".", 1)[0]
            if root in live or root in BUILTIN_REFS or root in BUILTIN_SERIES:
                continue
            live.add(root)
            expr = decls.get(root)
            if expr is None:
                continue
            for dep in self._free_idents(expr):
                if dep not in live:
                    queue.append(dep)
        return live

    def _emit_expr(self, expr: Node | None, *, name_hint: str | None = None, expected: str | None = None) -> Ref | None:
        if expr is None:
            return None
        if isinstance(expr, Ident):
            if expr.name in self.var_refs:
                ref = self.var_refs[expr.name]
                if expected == "boolean" and ref.data_type == "scalar":
                    if self._patch_custom_output_type(ref.node_id, ref.handle, "boolean"):
                        ref = Ref(ref.node_id, ref.handle, "boolean")
                        self.var_refs[expr.name] = ref
                return ref
            if expr.name in BUILTIN_SERIES:
                return Ref(self.feed_id, "ohlcv", "ohlcv")
            if expr.name in self.input_defs:
                value = self.input_defs[expr.name].get("default", 0)
                if expected == "boolean" and isinstance(value, bool):
                    return self._custom(
                        Literal(value=value, line=expr.line, col=expr.col),
                        name_hint=expr.name,
                        expected="boolean",
                    )
                return self._constant(value)
            return self._custom(expr, name_hint=name_hint or expr.name, expected=expected)
        if isinstance(expr, Literal):
            if expected == "boolean" and isinstance(expr.value, bool):
                return self._custom(expr, name_hint=name_hint or "value", expected="boolean")
            return self._constant(expr.value)
        if isinstance(expr, Call):
            if self._is_request_security_call(expr):
                return self._emit_request_security(expr, name_hint=name_hint, expected=expected)
            return self._emit_call(expr, name_hint=name_hint, expected=expected)
        if isinstance(expr, BinaryOp):
            if expr.op in {">", "<", ">=", "<=", "==", "!="}:
                if self._contains_complex_expr(expr.left) or self._contains_complex_expr(expr.right):
                    return self._custom(expr, name_hint=name_hint, expected="boolean")
                node_id = self._add_node("compare", {"operator": expr.op}, x=440, y=120 + self._seq * 20)
                self._connect_expr(expr.left, node_id, "a")
                self._connect_expr(expr.right, node_id, "b")
                self.summary.n_standard += 1
                return Ref(node_id, "signal", "boolean")
            if expr.op in {"and", "or"}:
                node_type = "and-gate" if expr.op == "and" else "or-gate"
                node_id = self._add_node(node_type, {}, x=660, y=120 + self._seq * 20)
                self._connect_expr(expr.left, node_id, "a", expected="boolean")
                self._connect_expr(expr.right, node_id, "b", expected="boolean")
                self.summary.n_standard += 1
                return Ref(node_id, "result", "boolean")
            return self._custom(expr, name_hint=name_hint, expected=expected)
        if isinstance(expr, UnaryOp) and expr.op == "not":
            node_id = self._add_node("not-gate", {}, x=660, y=120 + self._seq * 20)
            self._connect_expr(expr.operand, node_id, "signal", expected="boolean")
            self.summary.n_standard += 1
            return Ref(node_id, "inverted", "boolean")
        return self._custom(expr, name_hint=name_hint, expected=expected)

    def _emit_call(
        self,
        call: Call,
        *,
        name_hint: str | None,
        expected: str | None = None,
        gate: Node | None = None,
    ) -> Ref:
        call_name = self._call_name(call)
        if self._is_ignored_top_level(call):
            return Ref(self.feed_id, "ohlcv", "ohlcv")
        if self._is_unsupported_pine_action(call_name):
            # Already reported in _collect_pine_action_support. Return a
            # harmless feed ref so an unsupported side-effect call does not
            # become a bogus pine-custom indicator.
            return Ref(self.feed_id, "ohlcv", "ohlcv")
        if call_name == "strategy.exit" and self._strategy_exit_has_risk_order(call):
            # strategy.exit with price/tick/trailing exits places risk orders;
            # it is not a market exit signal. The actual expressions are
            # wired into stop-loss/take-profit/trailing risk nodes.
            return Ref(self.feed_id, "ohlcv", "ohlcv")
        if call_name in {"strategy.close_all", "strategy.cancel", "strategy.cancel_all"}:
            return self._emit_pine_action_signal(call, gate=gate)
        alert_ref = self._emit_alert_signal(call, gate=gate, expected=expected)
        if alert_ref is not None:
            return alert_ref
        rule = lookup_pattern(call)
        if rule is None:
            return self._custom(call, name_hint=name_hint or call_name, expected=expected)
        try:
            result = rule(call)
            self._patch_tr_sma_to_atr(result)
            if not self._can_use_standard_inputs(result):
                raise ValueError("mapped node cannot represent non-OHLCV source expression")
            node_type = self._normalize_type(result)
            if call_name in {"strategy.close", "strategy.exit"}:
                exit_direction = self._strategy_exit_direction(call)
                if exit_direction == "short":
                    node_type = "exit-short"
                elif exit_direction is None and node_type == "exit-long":
                    # from_entry / entry-id lookup miss. The NORMALIZED_TYPES
                    # default of exit-long is wrong for short-only scripts.
                    # Fall back to script-wide direction inspection: if the
                    # script ONLY entered shorts, this close call is closing
                    # a short, not a long.
                    active = self._active_pine_exit_directions()
                    if active == {"short"}:
                        node_type = "exit-short"
            if gate is not None and node_type in {"entry-long", "entry-short", "exit-long", "exit-short"}:
                result.input_handles.setdefault("trigger", gate)
            elif node_type in {"entry-long", "entry-short", "exit-long", "exit-short"}:
                result.input_handles.setdefault(
                    "trigger",
                    Literal(value=True, line=call.line, col=call.col),
                )
            if call_name in {"strategy.entry", "strategy.order"}:
                self._add_pine_entry_order_intent(call, result)
            elif call_name == "strategy.close":
                self._add_pine_close_intent(call, result)
            if (
                self._mtf_emit_depth > 0
                and node_type in _MTF_IMPLICIT_SOURCE_TYPES
                and "source" not in result.input_handles
            ):
                result.input_handles["source"] = Ident(name="close", line=call.line, col=call.col)
        except Exception:
            return self._custom(call, name_hint=name_hint or call_name, expected=expected)
        params = self._normalize_params(node_type, result.params)
        node_id = self._add_node(node_type, params, x=self._x_for_type(node_type), y=80 + self._seq * 20)
        self._apply_cross_params(call, node_type, params)
        for handle, src_expr in result.input_handles.items():
            self._connect_expr(src_expr, node_id, handle, expected=self._expected_for_handle(node_type, handle))
        self.summary.n_standard += 1
        out_handle, dtype = OUTPUT_HANDLES.get(node_type, ("value", "scalar"))
        return Ref(node_id, out_handle, dtype)

    def _is_unsupported_pine_action(self, name: str) -> bool:
        return (
            name.startswith("strategy.risk.")
        )

    def _strategy_exit_has_risk_order(self, call: Call) -> bool:
        return any(
            key in call.kwargs
            for key in {"stop", "limit", "profit", "loss", "trail_points", "trail_offset"}
        )

    def _pine_order_kind(self, call: Call) -> str:
        has_limit = "limit" in call.kwargs
        has_stop = "stop" in call.kwargs
        if has_limit and has_stop:
            return "stop_limit"
        if has_limit:
            return "limit"
        if has_stop:
            return "stop_market"
        return "market"

    def _add_pine_entry_order_intent(self, call: Call, result: MappingResult) -> None:
        result.params["pine_order_type"] = self._pine_order_kind(call)
        if len(call.args) >= 3 and "qty" not in call.kwargs:
            result.input_handles["qty"] = call.args[2]
        for src, handle in (("qty", "qty"), ("limit", "limit_price"), ("stop", "stop_price")):
            if src in call.kwargs:
                result.input_handles[handle] = call.kwargs[src]

    def _add_pine_close_intent(self, call: Call, result: MappingResult) -> None:
        if "qty" in call.kwargs:
            result.input_handles["qty"] = call.kwargs["qty"]
        if "qty_percent" in call.kwargs:
            result.params["pine_qty_percent"] = self._source(call.kwargs["qty_percent"])
        if "immediately" in call.kwargs:
            result.params["pine_immediately"] = self._source(call.kwargs["immediately"])

    def _active_pine_exit_directions(self) -> set[str]:
        """Return {long, short} present anywhere in the source script.

        Used by close_all / cancel_all (which target ALL open positions)
        and as a fallback when a strategy.close() / strategy.exit() call
        cannot resolve its from_entry id. Previously these emitted
        exit-long unconditionally — silently wrong for short-only or
        bidirectional scripts because the engine's exit-long only closes
        long positions.
        """
        return {d for d in self._entry_id_directions.values() if d in {"long", "short"}}

    def _emit_pine_action_signal(self, call: Call, *, gate: Node | None) -> Ref:
        directions = self._active_pine_exit_directions()
        if not directions:
            directions = {"long"}  # No entries seen; preserve historical default.
        # close_all / cancel_all close BOTH sides if both sides are
        # actively entered. Emit one exit node per direction the script
        # uses, all wired to the same trigger. Bidirectional scripts no
        # longer have their short side silently dropped.
        ordered = sorted(directions)  # deterministic: long before short
        node_types = [f"exit-{d}" for d in ordered]
        params = {
            "id": self._literal_str(call.args[0] if call.args else None) or "",
            "pine_command": self._call_name(call),
        }
        trigger = self._combine_gate(gate, call.kwargs.get("when"))
        if trigger is None:
            trigger = Literal(value=True, line=call.line, col=call.col)
        first_ref: Ref | None = None
        for node_type in node_types:
            node_id = self._add_node(
                node_type,
                dict(params),
                x=self._x_for_type(node_type),
                y=80 + self._seq * 20,
            )
            self._connect_expr(trigger, node_id, "trigger", expected="boolean")
            self.summary.n_standard += 1
            if first_ref is None:
                first_ref = Ref(node_id, "signal", "signal")
        assert first_ref is not None  # guaranteed by directions fallback above
        if len(node_types) > 1:
            self.summary.reasons.append(
                f"line {call.line}: {self._call_name(call)} emitted exit-long AND exit-short "
                "because the script uses both directions"
            )
        return first_ref

    def _strategy_exit_direction(self, call: Call) -> str | None:
        entry_id = None
        if self._call_name(call) == "strategy.close":
            entry_id = self._literal_str(call.args[0] if call.args else None)
        else:
            # strategy.exit(id, from_entry, ...) or strategy.exit(..., from_entry="S")
            entry_id = self._literal_str(call.kwargs.get("from_entry"))
            if entry_id is None and len(call.args) >= 2:
                entry_id = self._literal_str(call.args[1])
        if entry_id is None:
            return None
        return self._entry_id_directions.get(entry_id)

    def _emit_alert_signal(self, call: Call, *, gate: Node | None, expected: str | None) -> Ref | None:
        name = self._call_name(call)
        if name == "alertcondition" and call.args:
            gate = self._combine_gate(gate, call.args[0])
        elif name != "alert":
            return None
        if gate is None:
            self.summary.reasons.append(
                f"line {call.line}: alert without a condition was ignored because it cannot create an entry signal"
            )
            return Ref(self.feed_id, "ohlcv", "ohlcv")

        direction = self._infer_alert_direction(call, gate)
        if direction is None:
            self.summary.reasons.append(
                f"line {call.line}: alert ignored because it is not an entry webhook"
            )
            return Ref(self.feed_id, "ohlcv", "ohlcv")

        node_type = "entry-long" if direction == "long" else "entry-short"
        node_id = self._add_node(node_type, {"id": f"alert_{direction}"}, x=self._x_for_type(node_type), y=80 + self._seq * 20)
        self._connect_expr(gate, node_id, "trigger", expected="boolean")
        self.summary.n_standard += 1
        self.summary.reasons.append(
            f"line {call.line}: alert webhook inferred as {node_type} entry signal"
        )
        return Ref(node_id, "signal", "signal")

    def _normalize_type(self, result: MappingResult) -> str:
        node_type = NORMALIZED_TYPES.get(result.node_type, result.node_type)
        if node_type not in OUTPUT_HANDLES:
            raise ValueError(f"unsupported mapped node type {result.node_type}")
        return node_type

    def _normalize_params(self, node_type: str, params: dict[str, Any]) -> dict[str, Any]:
        params = {k: self._resolve_param_value(k, v) for k, v in params.items()}
        if node_type == "bollinger-bands":
            return {"period": params.get("period", 20), "std_dev": params.get("mult", 2.0)}
        if node_type == "supertrend":
            return {"period": params.get("atr_length", 10), "multiplier": params.get("factor", 3.0)}
        return params

    def _lift_input(self, target: str, value: Call) -> None:
        """Lift ``target = input.*(...)`` into ``input_defs`` and surface it as
        a tunable param in the summary regardless of which downstream consumer
        (standard node, pine-custom, or none) eventually picks it up.
        """
        meta = lift_input(value)
        self.input_defs[target] = meta
        if any(entry.get("name") == target for entry in self.summary.tunable_params):
            return
        entry: dict[str, Any] = {"name": target, "value": meta.get("default")}
        for key in ("type", "min", "max", "step", "label"):
            if key in meta:
                entry[key] = meta[key]
        self.summary.tunable_params.append(entry)

    def _resolve_param_value(self, name: str, value: Any) -> Any:
        if isinstance(value, str) and value in self.input_defs:
            meta = self.input_defs[value]
            out = {"value": meta.get("default")}
            for src, dst in (("min", "min"), ("max", "max"), ("step", "step"), ("label", "label")):
                if src in meta:
                    out[dst] = meta[src]
            for entry in self.summary.tunable_params:
                if entry.get("name") == value and "param" not in entry:
                    entry["param"] = name
                    break
            return out
        return value

    def _apply_cross_params(self, call: Call, node_type: str, params: dict[str, Any]) -> None:
        if node_type != "crossover":
            return
        name = self._call_name(call)
        if name == "ta.crossunder":
            params["type"] = "cross_below"
        else:
            params["type"] = "cross_above"

    def _patch_tr_sma_to_atr(self, result: MappingResult) -> None:
        source_expr = result.input_handles.get("source")
        if result.node_type != "indicator-sma" or not self._is_member(source_expr, "ta", "tr"):
            return
        result.node_type = "indicator-atr"
        result.params = {"period": result.params.get("period", 14)}
        result.input_handles.pop("source", None)

    def _can_use_standard_inputs(self, result: MappingResult) -> bool:
        source_expr = result.input_handles.get("source")
        return source_expr is None or (
            isinstance(source_expr, Ident) and source_expr.name in BUILTIN_SERIES
        )

    def _expected_for_handle(self, node_type: str, handle: str) -> str | None:
        if handle in {"trigger", "signal", "long_trigger", "short_trigger"}:
            return "boolean"
        if node_type in {"and-gate", "or-gate", "not-gate"}:
            return "boolean"
        return None

    def _connect_expr(
        self,
        expr: Node | None,
        target: str,
        target_handle: str,
        *,
        expected: str | None = None,
    ) -> None:
        ref = self._emit_expr(expr, expected=expected)
        if ref is None:
            return
        self._add_edge(ref.node_id, ref.handle, target, target_handle)
        if target_handle == "source" and isinstance(expr, Ident) and expr.name in BUILTIN_SERIES:
            self._patch_node_params(target, {"source_field": expr.name})

    def _constant(self, value: Any) -> Ref:
        node_id = self._add_node("constant-value", {"value": 0 if value is None else value}, x=220, y=120 + self._seq * 20)
        self.summary.n_standard += 1
        return Ref(node_id, "value", "scalar")

    def _custom(self, expr: Node, *, name_hint: str | None, expected: str | None = None) -> Ref:
        output_name = name_hint or "output"
        output_type = "boolean" if expected == "boolean" or self._looks_boolean(expr) else "scalar"
        # CSE: if an identical pine-custom (same snippet, same upstream
        # wirings, same output type) was already emitted, return the
        # cached Ref instead of creating a duplicate. Concretely this
        # collapses the two `output = strategy.position_size` nodes that
        # Pine `if cond and strategy.position_size == 0` produces (one
        # per `if`) into one shared node. The pine-custom output handle
        # accepts multiple OUTGOING edges, so dedup is safe.
        cse_key = self._custom_cse_key(expr, output_name, output_type)
        cached_pre = self._custom_cse_cache.get(cse_key)
        if cached_pre is not None:
            return cached_pre
        # `_free_idents` walks Ident nodes everywhere including a Call's
        # callee, so it picks up user-defined function NAMES (e.g.
        # `mySmooth` in `mySmooth(hlc3val, 14)`). Those names refer to
        # FuncDefs the snippet inlines via `_udf_prelude` below — they
        # are NOT external inputs. Listing them in `signature.inputs`
        # makes the engine try to wire a nonexistent upstream and hand
        # the interpreter `NA` for a port that should never have existed.
        # Filter UDF names out before building the input signature.
        raw_free_refs = sorted(n for n in self._free_idents(expr) if n not in self.user_fns)
        param_refs = [name for name in raw_free_refs if name in self.input_defs]
        free_refs = [name for name in raw_free_refs if name not in self.input_defs]
        inputs = []
        for name in free_refs:
            if name in self.var_refs:
                dtype = self.var_refs[name].data_type
            elif name in BUILTIN_SERIES:
                dtype = "ohlcv"
            else:
                dtype = "scalar"
            inputs.append({"name": name, "type": dtype})
        runtime_params: dict[str, dict[str, Any]] = {}
        for name in param_refs:
            meta = self.input_defs[name]
            runtime_params[name] = {"value": meta.get("default"), "type": meta.get("type", "string")}
            for key in ("min", "max", "step", "label"):
                if key in meta:
                    runtime_params[name][key] = meta[key]
        # Inline any user-defined functions the expression calls so the
        # runtime Pine interpreter can resolve them. Without this the
        # snippet contains only the call site and the interpreter raises
        # ``UnknownCallError`` at evaluation time.
        prelude = _udf_prelude(expr, BUILTIN_REFS, self.user_fns)
        params = {
            "display_name": output_name,
            "pine_snippet": prelude + f"{output_name} = {self._source(expr)}",
            "signature": {
                "inputs": inputs,
                "outputs": [{"name": output_name, "type": output_type}],
            },
            "params": runtime_params,
            "exec_mode": "interpreter",
            "import_reason": f"no standard node mapping for {self._source(expr)}",
        }
        node_id = self._add_node("pine-custom", params, x=440, y=140 + self._seq * 20)
        for name in free_refs:
            if name in self.var_refs:
                ref = self.var_refs[name]
                self._add_edge(ref.node_id, ref.handle, node_id, name)
            elif name in BUILTIN_SERIES:
                self._add_edge(self.feed_id, "ohlcv", node_id, name)
        self.summary.n_custom += 1
        self.summary.reasons.append(params["import_reason"])
        ref = Ref(node_id, output_name, output_type)
        self._custom_cse_cache[cse_key] = ref
        return ref

    def _custom_cse_key(self, expr: Node, output_name: str, output_type: str) -> tuple[Any, ...]:
        """Build a hashable key that uniquely identifies a pine-custom node
        for CSE purposes. Two expressions produce the same key iff their
        emitted snippet, upstream wirings, runtime params, and output
        shape are all identical — anything that affects the engine's
        computed value must be in the key.
        """
        raw_free_refs = sorted(n for n in self._free_idents(expr) if n not in self.user_fns)
        upstream: list[tuple[str, str | None, str | None]] = []
        for name in raw_free_refs:
            if name in self.input_defs:
                meta = self.input_defs[name]
                upstream.append((f"input:{name}", str(meta.get("default")), str(meta.get("type"))))
            elif name in self.var_refs:
                ref = self.var_refs[name]
                upstream.append((name, ref.node_id, ref.handle))
            elif name in BUILTIN_SERIES:
                upstream.append((name, self.feed_id, "ohlcv"))
            else:
                upstream.append((name, None, None))
        return (
            self._source(expr),
            output_name,
            output_type,
            tuple(upstream),
        )

    def _emit_stateful_accumulator(self, stmt: Assign) -> Ref:
        """Fuse a ``var X = init`` + ``X := f(X, ...)`` pair into one pine-custom node.

        When the walrus RHS references its own target, the accumulation must
        live inside the interpreter's persistent_state — wiring the target as
        an upstream input from the constant-init node would reset it to the
        init value every bar.
        """
        target = stmt.target
        var_decl = self._var_decl_nodes[target]
        init_src = self._source(var_decl.value)
        kw = "varip" if var_decl.is_varip else "var"

        prelude = _udf_prelude(stmt.value, BUILTIN_REFS, self.user_fns)
        pine_snippet = f"{prelude}{kw} {target} = {init_src}\n{target} := {self._source(stmt.value)}"

        raw_free_refs = sorted(
            n for n in self._free_idents(stmt.value)
            if n not in self.user_fns and n != target
        )
        param_refs = [name for name in raw_free_refs if name in self.input_defs]
        free_refs = [name for name in raw_free_refs if name not in self.input_defs]

        inputs = []
        for name in free_refs:
            if name in self.var_refs:
                dtype = self.var_refs[name].data_type
            elif name in BUILTIN_SERIES:
                dtype = "ohlcv"
            else:
                dtype = "scalar"
            inputs.append({"name": name, "type": dtype})

        runtime_params: dict[str, dict[str, Any]] = {}
        for name in param_refs:
            meta = self.input_defs[name]
            runtime_params[name] = {"value": meta.get("default"), "type": meta.get("type", "string")}
            for key in ("min", "max", "step", "label"):
                if key in meta:
                    runtime_params[name][key] = meta[key]

        output_type = "boolean" if self._looks_boolean(stmt.value) else "scalar"
        params = {
            "display_name": target,
            "pine_snippet": pine_snippet,
            "signature": {
                "inputs": inputs,
                "outputs": [{"name": target, "type": output_type}],
            },
            "params": runtime_params,
            "exec_mode": "interpreter",
            "import_reason": f"stateful accumulator: {kw} {target}",
        }
        node_id = self._add_node("pine-custom", params, x=440, y=140 + self._seq * 20)
        for name in free_refs:
            if name in self.var_refs:
                ref = self.var_refs[name]
                self._add_edge(ref.node_id, ref.handle, node_id, name)
            elif name in BUILTIN_SERIES:
                self._add_edge(self.feed_id, "ohlcv", node_id, name)
        self.summary.n_custom += 1
        self.summary.reasons.append(params["import_reason"])
        return Ref(node_id, target, output_type)

    def _sizing_params_from_strategy(self) -> dict[str, Any]:
        """Translate the parsed ``strategy(...)`` declaration into the
        sizing node's params.

        Pine's ``default_qty_type=strategy.percent_of_equity`` /
        ``default_qty_value=N`` maps directly onto ``fixed-percentage``
        with ``size_pct=N``. Without honouring this, every imported
        strategy traded at the importer's hardcoded ``size_pct=2``
        regardless of what the source script actually requested — a
        47.5× position-size error for the canonical 95% pine template.
        """
        props = getattr(self, "_strategy_props", {}) or {}
        qty_type = str(props.get("default_qty_type") or "")
        qty_value = props.get("default_qty_value")
        size_pct = 2
        if qty_type.endswith("percent_of_equity") and isinstance(qty_value, (int, float)):
            size_pct = qty_value
        leverage = props.get("leverage", 1)
        leverage_int = int(leverage) if isinstance(leverage, (int, float)) else 1
        return {"size_pct": size_pct, "leverage": leverage_int}

    def _match_atr_bracket(self, expr: Node | None) -> float | None:
        """If ``expr`` matches the canonical Pine ATR-bracket pattern
        ``close ± K * atrIdent`` (where ``K`` is a literal or input default
        and ``atrIdent`` resolves to a ``ta.atr`` node), return ``K`` as a
        float. Otherwise return None.

        Recognising this pattern lets the importer collapse the four
        pine-custom math nodes (`close±K*atrVal` for long-stop, short-stop,
        long-tp, short-tp) into a single ``atr_based`` stop-loss /
        take-profit configuration — the engine already implements that
        mode (see ``_calculate_stop_distance`` for ``type='atr_based'``).
        """
        if expr is None or not isinstance(expr, BinaryOp) or expr.op not in {"+", "-"}:
            return None
        if not (isinstance(expr.left, Ident) and expr.left.name == "close"):
            return None
        rhs = expr.right
        if not (isinstance(rhs, BinaryOp) and rhs.op == "*"):
            return None

        def eval_mult(node: Node) -> float | None:
            if isinstance(node, Literal) and isinstance(node.value, (int, float)):
                return float(node.value)
            if isinstance(node, Ident) and node.name in self.input_defs:
                default = self.input_defs[node.name].get("default")
                if isinstance(default, (int, float)):
                    return float(default)
            return None

        def is_atr_ident(node: Node) -> bool:
            if not isinstance(node, Ident) or node.name not in self.var_refs:
                return False
            src_id = self.var_refs[node.name].node_id
            src_node = next((n for n in self.nodes if n["id"] == src_id), None)
            return bool(src_node and src_node.get("type") == "atr")

        # ``K * atr`` or ``atr * K`` — both orderings.
        for mult_node, atr_node in ((rhs.left, rhs.right), (rhs.right, rhs.left)):
            mult = eval_mult(mult_node)
            if mult is not None and is_atr_ident(atr_node):
                return mult
        return None

    def _try_lift_brackets_to_atr_based(self, kind: str) -> float | None:
        """If every bracket of ``kind`` (``"stop"`` or ``"limit"``) on every
        direction matches ``close ± K * atrIdent`` with the same ``K``,
        return ``K``. Otherwise return None (caller falls back to
        ``pine_price`` mode and wires the explicit prices).
        """
        attr = "stop" if kind == "stop" else "limit"
        exprs = [getattr(b, attr) for b in self._exit_brackets if getattr(b, attr) is not None]
        if not exprs:
            return None
        multipliers = {self._match_atr_bracket(e) for e in exprs}
        if None in multipliers or len(multipliers) != 1:
            return None
        return next(iter(multipliers))

    def _add_execution_chain(self, entry_ref: Ref) -> None:
        portfolio = self._add_node("portfolio-state", {}, x=880, y=180)
        sizing_params = self._sizing_params_from_strategy()
        sizing = self._add_node("fixed-percentage", sizing_params, x=1100, y=80)
        has_stop_brackets = any(b.stop is not None for b in self._exit_brackets)
        has_limit_brackets = any(b.limit is not None for b in self._exit_brackets)
        has_loss_brackets = any(b.loss is not None for b in self._exit_brackets)
        has_profit_brackets = any(b.profit is not None for b in self._exit_brackets)
        has_trailing_brackets = any(
            b.trail_points is not None or b.trail_offset is not None
            for b in self._exit_brackets
        )
        atr_stop_mult = self._try_lift_brackets_to_atr_based("stop") if has_stop_brackets else None
        # take-profit doesn't support atr_based in the engine or catalog
        # (only fixed_pct / r_multiple / volatility_scaled / pine_price /
        # pine_ticks), so leave TP brackets on the pine_price path even
        # when the expression matches. A future change touching the
        # catalog + engine together could collapse this further.
        atr_tp_mult = None
        if atr_stop_mult is not None:
            stop_params: dict[str, Any] = {"type": "atr_based", "atr_multiplier": atr_stop_mult}
            self.summary.reasons.append(
                f"strategy.exit stop=close ± {atr_stop_mult} * atr collapsed to atr_based stop-loss"
            )
        elif has_stop_brackets:
            stop_params = {"type": "pine_price", "distance": 3}
        elif has_loss_brackets:
            stop_params = {"type": "pine_ticks", "distance": 3}
        else:
            stop_params = {"distance": 3}
        stop = self._add_node("stop-loss", stop_params, x=1320, y=80)
        take_profit = None
        if has_limit_brackets or has_profit_brackets:
            if atr_tp_mult is not None:
                tp_params: dict[str, Any] = {"type": "atr_based", "atr_multiplier": atr_tp_mult}
                self.summary.reasons.append(
                    f"strategy.exit limit=close ± {atr_tp_mult} * atr collapsed to atr_based take-profit"
                )
            elif has_limit_brackets:
                tp_params = {"type": "pine_price", "distance": 6}
            else:
                tp_params = {"type": "pine_ticks", "distance": 6}
            take_profit = self._add_node("take-profit", tp_params, x=1540, y=80)
        trailing_stop = None
        if has_trailing_brackets:
            trailing_stop = self._add_node("trailing-stop", {"type": "pine_ticks"}, x=1760, y=80)
        execution_x = 1980 if trailing_stop else 1760 if take_profit else 1540
        execution = self._add_node("market-order", {"slippage_bps": 5}, x=execution_x, y=80)
        self._add_edge(entry_ref.node_id, entry_ref.handle, sizing, "signal")
        self._add_edge(portfolio, "portfolio", sizing, "portfolio")
        self._add_edge(sizing, "order", stop, "order")
        self._add_edge(self.feed_id, "ohlcv", stop, "price")
        # atr_based mode reads ATR from any `__atr` var in _vars; no
        # explicit wiring needed (stop-loss has no `atr` input handle).
        # The lone ATR node already in the graph is what the engine picks.
        if atr_stop_mult is None:
            self._connect_exit_bracket_prices(stop, kind="stop")
            self._connect_exit_bracket_ticks(stop, kind="loss")
        if take_profit is not None:
            self._add_edge(stop, "guarded", take_profit, "order")
            self._add_edge(self.feed_id, "ohlcv", take_profit, "price")
            if atr_tp_mult is None:
                self._connect_exit_bracket_prices(take_profit, kind="take_profit")
                self._connect_exit_bracket_ticks(take_profit, kind="profit")
            upstream_order_node = take_profit
        else:
            upstream_order_node = stop
        if trailing_stop is not None:
            self._add_edge(upstream_order_node, "guarded", trailing_stop, "order")
            self._add_edge(self.feed_id, "ohlcv", trailing_stop, "price")
            self._connect_exit_trailing_ticks(trailing_stop)
            self._add_edge(trailing_stop, "guarded", execution, "order")
        else:
            self._add_edge(upstream_order_node, "guarded", execution, "order")

    def _connect_exit_bracket_prices(self, target: str, *, kind: str) -> None:
        used_handles: set[str] = set()
        for bracket in self._exit_brackets:
            expr = bracket.stop if kind == "stop" else bracket.limit
            if expr is None:
                continue
            if bracket.direction == "long":
                handle = "long_stop_price" if kind == "stop" else "long_take_profit_price"
            elif bracket.direction == "short":
                handle = "short_stop_price" if kind == "stop" else "short_take_profit_price"
            else:
                handle = "stop_price" if kind == "stop" else "take_profit_price"
            if handle in used_handles:
                self._reject_once(
                    f"line {bracket.line}: multiple strategy.exit {kind.replace('_', '-')} prices "
                    f"target {handle}; only the first one can be represented by the current backtest graph."
                )
                continue
            used_handles.add(handle)
            self._connect_expr(expr, target, handle, expected="scalar")

    def _connect_exit_trailing_ticks(self, target: str) -> None:
        points_connected = False
        offset_connected = False
        for bracket in self._exit_brackets:
            if bracket.trail_points is not None and not points_connected:
                self._connect_expr(bracket.trail_points, target, "trail_points", expected="scalar")
                points_connected = True
            if bracket.trail_offset is not None and not offset_connected:
                self._connect_expr(bracket.trail_offset, target, "trail_offset", expected="scalar")
                offset_connected = True
            if points_connected and offset_connected:
                break

    def _connect_exit_bracket_ticks(self, target: str, *, kind: str) -> None:
        used_handles: set[str] = set()
        for bracket in self._exit_brackets:
            expr = bracket.loss if kind == "loss" else bracket.profit
            if expr is None:
                continue
            if bracket.direction == "long":
                handle = "long_loss_ticks" if kind == "loss" else "long_profit_ticks"
            elif bracket.direction == "short":
                handle = "short_loss_ticks" if kind == "loss" else "short_profit_ticks"
            else:
                handle = "loss_ticks" if kind == "loss" else "profit_ticks"
            if handle in used_handles:
                self._reject_once(
                    f"line {bracket.line}: multiple strategy.exit {kind} tick distances "
                    f"target {handle}; only the first one can be represented by the current backtest graph."
                )
                continue
            used_handles.add(handle)
            self._connect_expr(expr, target, handle, expected="scalar")

    def _add_node(self, node_type: str, params: dict[str, Any], *, x: int, y: int) -> str:
        self._seq += 1
        node_id = f"pine_{self._seq}_{node_type.replace('-', '_')}"
        self.nodes.append({
            "id": node_id,
            "type": node_type,
            "position": {"x": x, "y": y},
            "data": {"params": params},
        })
        return node_id

    def _add_edge(self, source: str, source_handle: str, target: str, target_handle: str) -> None:
        self.edges.append({
            "id": f"e_{len(self.edges) + 1}_{source}_{target}_{target_handle}",
            "source": source,
            "sourceHandle": source_handle,
            "target": target,
            "targetHandle": target_handle,
        })

    def _patch_node_params(self, node_id: str, patch: dict[str, Any]) -> None:
        for node in self.nodes:
            if node["id"] == node_id:
                node["data"]["params"].update(patch)
                return

    def _patch_custom_output_type(self, node_id: str, handle: str, data_type: str) -> bool:
        for node in self.nodes:
            if node["id"] != node_id or node.get("type") != "pine-custom":
                continue
            params = node.get("data", {}).get("params", {})
            signature = params.get("signature", {})
            for output in signature.get("outputs", []):
                if output.get("name") == handle:
                    output["type"] = data_type
                    return True
        return False

    def _combine_gate(self, parent: Node | None, child: Node | None) -> Node | None:
        if parent is None:
            return child
        if child is None:
            return parent
        return BinaryOp(
            line=getattr(child, "line", getattr(parent, "line", 0)),
            col=getattr(child, "col", getattr(parent, "col", 0)),
            op="and",
            left=parent,
            right=child,
        )

    def _infer_alert_direction(self, call: Call, gate: Node) -> str | None:
        text = " ".join(
            [
                self._source(gate),
                *(self._source(arg) for arg in call.args),
                *(self._source(arg) for arg in call.kwargs.values()),
            ]
        ).lower()
        close_words = ("close", "exit", "flat")
        is_close = any(word in text for word in close_words)
        has_long = any(word in text for word in ("long", "buy", "bull"))
        has_short = any(word in text for word in ("short", "sell", "bear"))
        if has_long and not has_short and not is_close:
            return "long"
        if has_short and not has_long and not is_close:
            return "short"
        if "validlong" in text or "risinglong" in text:
            return "long"
        if "validshort" in text or "risingshort" in text:
            return "short"
        return None

    def _is_input_call(self, expr: Node) -> bool:
        return (
            isinstance(expr, Call)
            and isinstance(expr.callee, MemberAccess)
            and isinstance(expr.callee.obj, Ident)
            and expr.callee.obj.name == "input"
        )

    def _is_request_security_call(self, expr: Node) -> bool:
        return (
            isinstance(expr, Call)
            and isinstance(expr.callee, MemberAccess)
            and isinstance(expr.callee.obj, Ident)
            and expr.callee.obj.name == "request"
            and expr.callee.member == "security"
        )

    def _resolve_mtf_tf_arg(self, call: Call) -> Call:
        """Return a copy of ``call`` with the TF arg substituted by its
        input-default literal when it's an Ident pointing at a lifted
        ``input.timeframe(...)``. ``classify_request_security`` requires a
        Literal TF to recognize the call as supported, so without this step
        the canonical ``sigTF = input.timeframe("60", ...)`` idiom slips
        through to a pine-custom spill.
        """
        if len(call.args) < 2:
            return call
        tf_arg = call.args[1]
        if not (isinstance(tf_arg, Ident) and tf_arg.name in self.input_defs):
            return call
        default = self.input_defs[tf_arg.name].get("default")
        if not isinstance(default, str):
            return call
        new_tf = Literal(value=default, line=tf_arg.line, col=tf_arg.col)
        return Call(
            callee=call.callee,
            args=[call.args[0], new_tf, *call.args[2:]],
            kwargs=dict(call.kwargs),
            line=call.line,
            col=call.col,
        )

    def _emit_request_security(
        self,
        call: Call,
        *,
        name_hint: str | None,
        expected: str | None = None,
    ) -> Ref:
        """Lift ``request.security(syminfo.tickerid, "TF", inner)`` into a side
        price-feed plus the inner indicator wired against that feed.

        Without this, ``request.security`` falls through to a ``pine-custom``
        spill whose interpreter snippet contains a literal ``request.security``
        call — the runtime cannot resample bars inside a per-node snippet, so
        the indicator value is wrong by construction. Modeling MTF as a side
        feed lets ``ta.rsi(close, 14)`` from the inner expression become a real
        ``indicator-rsi`` node wired to the side feed's OHLCV.
        """
        mtf = classify_request_security(self._resolve_mtf_tf_arg(call))
        if not mtf.supported:
            self._reject_once(
                f"line {call.line}: {mtf.reason or 'request.security not supported'}"
            )
            return self._custom(call, name_hint=name_hint, expected=expected)

        tf = _pine_tf_to_canonical(mtf.timeframe or "1h")
        side_feed_id = self._mtf_feed_by_tf.get(tf)
        if side_feed_id is None:
            side_feed_id = self._add_node(
                "price-feed",
                {
                    "asset": self._primary_asset,
                    "timeframe": tf,
                    "exchange": self._primary_exchange,
                },
                x=0,
                y=200 + 140 * self._mtf_feed_count,
            )
            self._mtf_feed_by_tf[tf] = side_feed_id
            self._mtf_feed_count += 1
            self.summary.n_standard += 1
            self.summary.reasons.append(
                f"line {call.line}: request.security lifted to side price-feed @ {tf}"
            )
        else:
            self.summary.reasons.append(
                f"line {call.line}: request.security reused side price-feed @ {tf}"
            )

        inner = mtf.inner_expr
        if inner is None:
            return Ref(side_feed_id, "ohlcv", "ohlcv")

        prior_feed = self.feed_id
        self.feed_id = side_feed_id
        self._mtf_emit_depth += 1
        try:
            ref = self._emit_expr(inner, name_hint=name_hint, expected=expected)
        finally:
            self.feed_id = prior_feed
            self._mtf_emit_depth -= 1

        if ref is None:
            return Ref(side_feed_id, "ohlcv", "ohlcv")
        return ref

    def _is_ignored_top_level(self, call: Call) -> bool:
        return self._is_visual_call(call) or self._call_name(call) in {"strategy", "indicator"}

    def _is_visual_call(self, expr: Node) -> bool:
        if not isinstance(expr, Call):
            return False
        name = self._call_name(expr)
        if name in {
            "plot",
            "plotshape",
            "plotchar",
            "plotcandle",
            "barcolor",
            "bgcolor",
            "fill",
            "hline",
            "table.new",
            "table.cell",
            "label.new",
            "line.new",
            "box.new",
        }:
            return True
        return bool(name and (
            name.startswith("table.")
            or name.startswith("label.")
            or name.startswith("line.")
            or name.startswith("box.")
        ))

    def _is_member(self, expr: Node | None, obj: str, member: str) -> bool:
        return (
            isinstance(expr, MemberAccess)
            and isinstance(expr.obj, Ident)
            and expr.obj.name == obj
            and expr.member == member
        )

    def _call_name(self, call: Call) -> str:
        def qname(node: Node) -> str | None:
            if isinstance(node, Ident):
                return node.name
            if isinstance(node, MemberAccess):
                base = qname(node.obj)
                return f"{base}.{node.member}" if base else node.member
            return None

        return qname(call.callee) or "custom"

    def _x_for_type(self, node_type: str) -> int:
        if node_type in {"entry-long", "entry-short", "exit-long", "exit-short"}:
            return 760
        if node_type in {"compare", "crossover"}:
            return 520
        return 260

    def _looks_boolean(self, expr: Node) -> bool:
        return isinstance(expr, BinaryOp) and expr.op in {">", "<", ">=", "<=", "==", "!=", "and", "or"}

    def _contains_complex_expr(self, expr: Node) -> bool:
        if isinstance(expr, (Call, Index)):
            return True
        if isinstance(expr, BinaryOp):
            return self._contains_complex_expr(expr.left) or self._contains_complex_expr(expr.right)
        if isinstance(expr, UnaryOp):
            return self._contains_complex_expr(expr.operand)
        return False

    def _free_idents(self, expr: Node) -> set[str]:
        refs: set[str] = set()

        def visit(node: Node | None) -> None:
            if node is None or isinstance(node, Literal):
                return
            if isinstance(node, Ident):
                refs.add(node.name)
                return
            if isinstance(node, MemberAccess):
                visit(node.obj)
                return
            for attr in ("left", "right", "operand", "callee", "cond", "then", "other", "target", "index", "value"):
                child = getattr(node, attr, None)
                if isinstance(child, list):
                    for item in child:
                        visit(item)
                elif isinstance(child, Node):
                    visit(child)
            if isinstance(node, Call):
                for arg in node.args:
                    visit(arg)
                for kwarg in node.kwargs.values():
                    visit(kwarg)

        visit(expr)
        return {r for r in refs if r not in {"ta", "math", "strategy", "input", "request"}}

    def _source(self, expr: Node) -> str:
        if isinstance(expr, Literal):
            if isinstance(expr.value, str):
                return repr(expr.value)
            if expr.value is None:
                return "na"
            return str(expr.value).lower() if isinstance(expr.value, bool) else str(expr.value)
        if isinstance(expr, Ident):
            return expr.name
        if isinstance(expr, MemberAccess):
            return f"{self._source(expr.obj)}.{expr.member}"
        if isinstance(expr, Index):
            return f"{self._source(expr.target)}[{self._source(expr.index)}]"
        if isinstance(expr, BinaryOp):
            return f"{self._source(expr.left)} {expr.op} {self._source(expr.right)}"
        if isinstance(expr, UnaryOp):
            return f"{expr.op} {self._source(expr.operand)}"
        if isinstance(expr, Call):
            args = [self._source(a) for a in expr.args]
            args.extend(f"{k}={self._source(v)}" for k, v in expr.kwargs.items())
            return f"{self._source(expr.callee)}({', '.join(args)})"
        if isinstance(expr, Ternary):
            return f"{self._source(expr.cond)} ? {self._source(expr.then)} : {self._source(expr.other)}"
        return expr.__class__.__name__


# ---------------------------------------------------------------------------
# Plan-aligned mapper API: map_program(prog) -> (graph, customs, summary)
# ---------------------------------------------------------------------------


@dataclass
class _MapState:
    nodes: list[dict] = field(default_factory=list)
    edges: list[dict] = field(default_factory=list)
    customs: list[dict] = field(default_factory=list)
    var_to_node_id: dict[str, str] = field(default_factory=dict)
    input_meta: dict[str, dict] = field(default_factory=dict)
    user_fns: dict[str, FuncDef] = field(default_factory=dict)
    summary: ImportSummary = field(default_factory=ImportSummary)


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _emit_price_feed(state: _MapState, asset: str = "BTC/USDT", timeframe: str = "1h", exchange: str = "binance") -> str:
    nid = _new_id("pf")
    state.nodes.append({
        "id": nid,
        "type": "price-feed",
        "position": {"x": 0, "y": 0},
        "data": {"params": {"asset": asset, "timeframe": timeframe, "exchange": exchange}},
    })
    state.summary.n_standard += 1
    return nid


def map_program(prog: Program) -> tuple[dict, list[dict], ImportSummary]:
    """Map a parsed Pine ``Program`` into a Studio graph_json + custom-node list.

    Returns a ``(graph, customs, summary)`` triple. The graph has the shape
    ``{"nodes": [...], "edges": [...]}``. ``customs`` is the spill-over list of
    pine-custom node descriptors emitted for constructs the standard catalog
    cannot represent (Phase 7 fully wires custom emit; this function emits
    standard nodes only).
    """
    state = _MapState()
    # Capture program-level user-defined functions so any custom-node
    # spill can inline their definitions into the emitted snippet.
    state.user_fns = collect_decls(prog).functions
    # Implicit primary price feed for the chart symbol.
    primary_feed = _emit_price_feed(state)
    for ohlcv_name in ("close", "open", "high", "low", "volume"):
        state.var_to_node_id[ohlcv_name] = primary_feed

    for stmt in prog.stmts:
        _map_stmt(stmt, state)

    graph = {"nodes": state.nodes, "edges": state.edges}
    return graph, state.customs, state.summary


def _map_stmt(stmt, state: _MapState) -> None:
    if isinstance(stmt, Call):
        _map_call_stmt(stmt, state)
        return
    if isinstance(stmt, IfExpr):
        for inner in (stmt.then or []) + (stmt.other or []):
            if isinstance(inner, Call):
                _map_call_stmt(inner, state, gate=stmt.cond)
        return
    if isinstance(stmt, Assign):
        _map_assign(stmt, state)
        return
    if isinstance(stmt, VarDecl):
        _map_assign(
            Assign(target=stmt.name, value=stmt.value, is_walrus=False, line=stmt.line, col=stmt.col),
            state,
        )
        return
    if isinstance(stmt, FuncDef):
        return


def _is_input_call(rhs) -> bool:
    return (
        isinstance(rhs, Call)
        and isinstance(rhs.callee, MemberAccess)
        and isinstance(rhs.callee.obj, Ident)
        and rhs.callee.obj.name == "input"
    )


def _is_request_security_call(rhs) -> bool:
    return (
        isinstance(rhs, Call)
        and isinstance(rhs.callee, MemberAccess)
        and isinstance(rhs.callee.obj, Ident)
        and rhs.callee.obj.name == "request"
        and rhs.callee.member == "security"
    )


def _is_studio_meta_call(call: Call) -> bool:
    """Top-level Pine calls that are studio metadata, not graph nodes."""
    if isinstance(call.callee, Ident) and call.callee.name in {
        "strategy",
        "indicator",
        "plot",
        "plotshape",
        "plotchar",
        "alertcondition",
    }:
        return True
    return False


def _substitute_input_args(call: Call, state: _MapState) -> Call:
    """Return a shallow copy of ``call`` with Ident args that point at an
    ``input.*()`` declaration replaced by ``Literal`` nodes carrying the
    sweep-meta dict shape ``{value, min, max, step, label}``.

    Task 6.9 — the mapping rules read the arg via ``arg.value`` and place it
    into ``params``, so by substituting the arg's value with the dict here
    we get sweep meta into ``params`` without re-doing per-rule plumbing.
    """
    substituted_args = []
    for arg in call.args:
        if isinstance(arg, Ident) and arg.name in state.input_meta:
            meta = state.input_meta[arg.name]
            sweep_val: dict[str, Any] = {"value": meta.get("default")}
            for key in ("min", "max", "step", "label"):
                if key in meta:
                    sweep_val[key] = meta[key]
            substituted_args.append(Literal(value=sweep_val, line=arg.line, col=arg.col))
        else:
            substituted_args.append(arg)
    substituted_kwargs: dict[str, Node] = {}
    for k, v in call.kwargs.items():
        if isinstance(v, Ident) and v.name in state.input_meta:
            meta = state.input_meta[v.name]
            sweep_val = {"value": meta.get("default")}
            for key in ("min", "max", "step", "label"):
                if key in meta:
                    sweep_val[key] = meta[key]
            substituted_kwargs[k] = Literal(value=sweep_val, line=v.line, col=v.col)
        else:
            substituted_kwargs[k] = v
    return Call(callee=call.callee, args=substituted_args, kwargs=substituted_kwargs,
                line=call.line, col=call.col)


def _map_assign(stmt: Assign, state: _MapState) -> None:
    rhs = stmt.value

    # 1. input.*() — lift into sweep metadata, no node emitted.
    if _is_input_call(rhs):
        meta = lift_input(rhs)
        state.input_meta[stmt.target] = meta
        state.summary.tunable_params.append({stmt.target: meta})
        return

    # 2. request.security — same-symbol MTF emits a side price-feed.
    if _is_request_security_call(rhs):
        mtf = classify_request_security(rhs)
        if mtf.supported:
            extra_feed = _emit_price_feed(state, timeframe=mtf.timeframe or "1h")
            state.var_to_node_id[stmt.target] = extra_feed
        else:
            state.summary.rejected.append(f"line {rhs.line}: {mtf.reason}")
        return

    # 3. Standard rule path.
    if isinstance(rhs, Call):
        rule = lookup_pattern(rhs)
        if rule is not None:
            # Substitute input-Ident args with sweep-meta literals so the rule
            # emits a dict-shaped param (Task 6.9).
            call_for_rule = _substitute_input_args(rhs, state)
            try:
                result = rule(call_for_rule)
            except (IndexError, AttributeError):
                # Rule registered for the callee shape but the specific call
                # didn't fit the expected arg/kwarg layout (e.g. exotic
                # `ta.rsi(close, length, anchor=…)` overload). Fall through
                # to custom-emit so the user still gets a working graph.
                _emit_custom_for_fallthrough(
                    stmt, state,
                    reason=f"line {rhs.line}: standard rule shape mismatch for '{stmt.target}'",
                )
                return
            nid = _emit_standard_node(result, state)
            state.var_to_node_id[stmt.target] = nid
            return

    # 4. Fallthrough — emit a pine-custom node so the expression survives
    # the round-trip and can be evaluated by the Pine interpreter at runtime.
    _emit_custom_for_fallthrough(
        stmt, state,
        reason=f"no matching node for expression at line {stmt.line}",
    )


def _emit_custom_for_fallthrough(stmt: Assign, state: _MapState, *, reason: str) -> None:
    custom = emit_custom_for_assign(
        stmt, BUILTIN_REFS,
        reason=reason,
        input_meta=state.input_meta,
        user_fns=state.user_fns,
    )
    state.customs.append(custom)
    state.nodes.append(custom)  # Also visualize on the canvas
    state.var_to_node_id[stmt.target] = custom["id"]
    state.summary.n_custom += 1
    state.summary.reasons.append(custom["data"]["import_reason"])


def _map_call_stmt(call: Call, state: _MapState, gate: Node | None = None) -> None:
    # Skip studio-metadata top-level calls like strategy("Mini").
    if _is_studio_meta_call(call):
        return

    rule = lookup_pattern(call)
    if rule is None:
        state.summary.reasons.append(
            f"line {call.line}: top-level call has no standard mapping — Phase 7 will emit custom node"
        )
        return

    call_for_rule = _substitute_input_args(call, state)
    try:
        result = rule(call_for_rule)
    except (IndexError, AttributeError):
        state.summary.reasons.append(
            f"line {call.line}: standard rule shape mismatch — would spill to custom in Phase 7"
        )
        return

    # If the rule provided no explicit trigger but the call sits under an `if`,
    # use the if-cond as the trigger expression.
    if "trigger" not in result.input_handles and gate is not None:
        result.input_handles["trigger"] = gate

    _emit_standard_node(result, state)


def _emit_standard_node(result: MappingResult, state: _MapState) -> str:
    nid = _new_id(result.node_type.split("-")[0][:3] or "n")
    state.nodes.append({
        "id": nid,
        "type": result.node_type,
        "position": {"x": 0, "y": 0},
        "data": {"params": dict(result.params)},
    })
    for handle, ast_src in result.input_handles.items():
        src_id = _resolve_source(ast_src, state)
        if src_id is not None:
            state.edges.append({
                "source": src_id,
                "sourceHandle": "out",
                "target": nid,
                "targetHandle": handle,
            })
    state.summary.n_standard += 1
    return nid


def _resolve_source(ast_node, state: _MapState) -> str | None:
    """Resolve an AST expression to a source-node id.

    - ``Ident`` referencing a previously-bound variable returns the producing node id.
    - ``MemberAccess`` resolves the root identifier (e.g. ``syminfo.tickerid``
      maps to the primary feed).
    - ``Call`` arguments are materialized inline by recursing through the rule
      registry (e.g. ``ta.crossover`` inside ``strategy.entry(when=...)``).
    """
    if isinstance(ast_node, Ident):
        return state.var_to_node_id.get(ast_node.name)
    if isinstance(ast_node, MemberAccess):
        if isinstance(ast_node.obj, Ident):
            return state.var_to_node_id.get(ast_node.obj.name)
        return None
    if isinstance(ast_node, Call):
        rule = lookup_pattern(ast_node)
        if rule is None:
            return None
        call_for_rule = _substitute_input_args(ast_node, state)
        try:
            result = rule(call_for_rule)
        except (IndexError, AttributeError):
            return None
        return _emit_standard_node(result, state)
    return None
