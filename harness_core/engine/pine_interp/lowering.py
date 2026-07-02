from harness_core.pine_parser.ast_nodes import (
    Literal, Ident, BinaryOp, UnaryOp, Call, MemberAccess, Index,
    Ternary, IfExpr, ForLoop, WhileLoop, Assign, VarDecl, FuncDef, Switch, Program,
)
from harness_core.engine.pine_interp.values import (
    NA,
    na_add, na_sub, na_mul, na_div, na_mod, na_neg,
    na_lt, na_le, na_gt, na_ge, na_eq, na_neq,
    na_and, na_or, na_not,
)
from harness_core.engine.pine_interp.dispatch import lookup as dispatch_lookup, register as dispatch_register
from harness_core.engine.pine_interp.errors import UnknownCallError, IterationLimitExceeded
from harness_core.engine.pine_interp.context import InterpContext
from harness_core.engine.pine_interp.sandbox import check_deadline


ITER_CAP = 10_000  # default; overridable via sandbox config


# ta.* function names that should route through the source-series history
# at lower-time, rather than through generic call dispatch.
TA_NAMES = {
    "ta.sma", "ta.ema", "ta.rma", "ta.wma", "ta.vwma", "ta.rsi",
    "ta.atr", "ta.adx", "ta.macd", "ta.bb", "ta.stoch",
    "ta.highest", "ta.lowest", "ta.change", "ta.mom", "ta.roc",
    "ta.linreg", "ta.correlation", "ta.cci", "ta.cmo", "ta.willr",
    "ta.obv", "ta.mfi", "ta.cmf",
}

TA_MULTI_PERIOD_INDEX = {
    "ta.atr": 0,
    "ta.adx": 0,
    "ta.stoch": 3,
    "ta.cci": 1,
    "ta.wpr": 0,
    "ta.willr": 0,
    "ta.uo": 0,
    "ta.mfi": 1,
    "ta.cmf": 1,
    "ta.obv": 0,
    "ta.medprice": 0,
    "ta.typprice": 0,
    "ta.weighted_close": 0,
    "ta.correlation": 2,
}


BIN_OPS = {
    "+": na_add, "-": na_sub, "*": na_mul, "/": na_div, "%": na_mod,
    "<": na_lt, "<=": na_le, ">": na_gt, ">=": na_ge,
    "==": na_eq, "!=": na_neq, "and": na_and, "or": na_or,
}


def _call_name(call):
    if isinstance(call.callee, MemberAccess) and isinstance(call.callee.obj, Ident):
        return f"{call.callee.obj.name}.{call.callee.member}"
    if isinstance(call.callee, Ident):
        return call.callee.name
    return None


def _member_name(node):
    if isinstance(node, MemberAccess) and isinstance(node.obj, Ident):
        return f"{node.obj.name}.{node.member}"
    return None


def lower(node):
    """Return a callable (ctx, bar_data) -> value."""
    if isinstance(node, Literal):
        v = node.value
        return lambda ctx, bar: NA if v is None else v
    if isinstance(node, Ident):
        name = node.name
        def _read(ctx, bar):
            if name in bar:
                return bar[name]
            try:
                return ctx.lookup(name)
            except NameError:
                return NA
        return _read
    if isinstance(node, MemberAccess):
        name = _member_name(node)
        def _read_member(ctx, bar):
            if name and name in bar:
                return bar[name]
            try:
                return ctx.lookup(name or "")
            except NameError:
                return NA
        return _read_member
    if isinstance(node, Index):
        if isinstance(node.target, Ident):
            target_name = node.target.name
            idx_fn = lower(node.index)
            def _hist(ctx, bar):
                lookback = idx_fn(ctx, bar)
                return ctx.history_at(target_name, int(lookback) if lookback is not NA else 0)
            return _hist
    if isinstance(node, BinaryOp):
        fn = BIN_OPS[node.op]
        l, r = lower(node.left), lower(node.right)
        return lambda ctx, bar: fn(l(ctx, bar), r(ctx, bar))
    if isinstance(node, UnaryOp):
        operand = lower(node.operand)
        if node.op == "-":
            return lambda ctx, bar: na_neg(operand(ctx, bar))
        if node.op == "not":
            return lambda ctx, bar: na_not(operand(ctx, bar))
    if isinstance(node, Call):
        name = _call_name(node)
        # Special-case ta.* — route through source-series history rather than
        # through generic dispatch (which would pass the *current bar* value).
        if name in TA_NAMES:
            ta_fn = dispatch_lookup(name)
            if ta_fn is None:
                raise UnknownCallError(f"unknown ta call '{name}' at {node.line}:{node.col}")
            if hasattr(ta_fn, "series_names"):
                period_idx = TA_MULTI_PERIOD_INDEX.get(name, len(node.args) - 1)
                period_fn = lower(node.args[period_idx]) if len(node.args) > period_idx else (lambda c, b: 1)
                def _multi_ta(ctx, bar):
                    period = period_fn(ctx, bar)
                    if period is NA:
                        return NA
                    return ta_fn._call_per_bar(ctx, int(period))
                return _multi_ta
            source_node = node.args[0] if node.args else None
            if isinstance(source_node, Ident):
                source_name = source_node.name
            else:
                source_name = _member_name(source_node) or f"_tmp_{node.line}_{node.col}"
            period_fn = lower(node.args[1]) if len(node.args) > 1 else (lambda c, b: 0)
            def _ta(ctx, bar):
                period = period_fn(ctx, bar)
                if period is NA:
                    return NA
                return ta_fn._call_per_bar(ctx, source_name, int(period))
            return _ta
        fn = dispatch_lookup(name) if name else None
        if fn is None:
            raise UnknownCallError(f"unknown call '{name}' at {node.line}:{node.col}")
        arg_fns = [lower(a) for a in node.args]
        kw_fns = {k: lower(v) for k, v in node.kwargs.items()}
        return lambda ctx, bar: fn(
            *[a(ctx, bar) for a in arg_fns],
            **{k: v(ctx, bar) for k, v in kw_fns.items()},
        )
    if isinstance(node, Ternary):
        c, t, o = lower(node.cond), lower(node.then), lower(node.other)
        return lambda ctx, bar: t(ctx, bar) if c(ctx, bar) else o(ctx, bar)
    if isinstance(node, IfExpr):
        c = lower(node.cond)
        then_fn = _lower_block(node.then)
        other_fn = _lower_block(node.other) if node.other else (lambda ctx, bar: NA)
        return lambda ctx, bar: then_fn(ctx, bar) if c(ctx, bar) else other_fn(ctx, bar)
    if isinstance(node, ForLoop):
        start_fn, end_fn = lower(node.start), lower(node.end)
        body_fn = _lower_block(node.body)
        var_name = node.var
        def _loop(ctx, bar):
            s = start_fn(ctx, bar)
            e = end_fn(ctx, bar)
            if s is NA or e is NA:
                return NA
            count = abs(int(e) - int(s)) + 1
            if count > ITER_CAP:
                raise IterationLimitExceeded(
                    f"for loop iter count {count} exceeds cap {ITER_CAP}"
                )
            result = NA
            step = 1 if e >= s else -1
            for i in range(int(s), int(e) + step, step):
                check_deadline()
                ctx.bar_state[var_name] = i
                result = body_fn(ctx, bar)
            return result
        return _loop
    if isinstance(node, WhileLoop):
        cond_fn = lower(node.cond)
        body_fn = _lower_block(node.body)
        def _while(ctx, bar):
            n = 0
            result = NA
            while cond_fn(ctx, bar):
                check_deadline()
                n += 1
                if n > ITER_CAP:
                    raise IterationLimitExceeded(
                        f"while loop exceeded cap {ITER_CAP}"
                    )
                result = body_fn(ctx, bar)
            return result
        return _while
    if isinstance(node, Assign):
        value_fn = lower(node.value)
        target = node.target
        if node.is_walrus:
            def _walrus(ctx, bar):
                v = value_fn(ctx, bar)
                # walrus modifies existing binding in persistent or bar state
                if target in ctx.persistent_state:
                    ctx.persistent_state[target] = v
                else:
                    ctx.bar_state[target] = v
                return v
            return _walrus
        def _assign(ctx, bar):
            v = value_fn(ctx, bar)
            ctx.assign(target, v)
            return v
        return _assign
    if isinstance(node, VarDecl):
        value_fn = lower(node.value)
        name = node.name
        def _vardecl(ctx, bar):
            if not ctx.is_var_initialized(name):
                v = value_fn(ctx, bar)
                ctx.set_var(name, v)
            return ctx.persistent_state.get(name, NA)
        return _vardecl
    # Fallthrough — implemented in subsequent tasks
    raise NotImplementedError(f"lower({type(node).__name__}) not yet supported")


def _lower_block(stmts: list):
    if not stmts:
        return lambda ctx, bar: NA
    lowered = [lower(s) for s in stmts]
    def run(ctx, bar):
        result = NA
        for f in lowered:
            check_deadline()
            result = f(ctx, bar)
        return result
    return run


def lower_program(prog: Program):
    """Lower a full program — collects FuncDefs and registers them as callable, then lowers stmts."""
    user_fns = {}
    body_stmts = []
    for stmt in prog.stmts:
        if isinstance(stmt, FuncDef):
            user_fns[stmt.name] = stmt
        else:
            body_stmts.append(stmt)

    # Build user function closures
    for name, fd in user_fns.items():
        params = fd.params
        body_fn = _lower_block(fd.body)
        def _make(params=params, body_fn=body_fn):
            def call(*args):
                # Use a child context to avoid clobbering caller's bar_state.
                # For v1 simplicity: a sub-context isolates parameter bindings.
                sub = InterpContext()
                for p, a in zip(params, args):
                    sub.bar_state[p] = a
                return body_fn(sub, {})
            return call
        dispatch_register(name, _make())

    body_lowered = [lower(s) for s in body_stmts]
    def run(ctx, bar):
        last = NA
        for f in body_lowered:
            last = f(ctx, bar)
        return last
    return run
