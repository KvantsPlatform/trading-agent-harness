import math as _m
from harness_core.engine.pine_interp.dispatch import register
from harness_core.engine.pine_interp.values import is_na, NA


def _wrap1(fn):
    def w(x):
        return NA if is_na(x) else fn(x)
    return w


register("math.abs",   _wrap1(abs))
register("math.log",   _wrap1(_m.log))
register("math.log10", _wrap1(_m.log10))
register("math.sqrt",  _wrap1(_m.sqrt))
register("math.exp",   _wrap1(_m.exp))
register("math.sin",   _wrap1(_m.sin))
register("math.cos",   _wrap1(_m.cos))
register("math.tan",   _wrap1(_m.tan))
register("math.floor", _wrap1(_m.floor))
register("math.ceil",  _wrap1(_m.ceil))
register("math.round", _wrap1(round))  # banker's rounding in py3
register("math.pow",   lambda x, y: NA if is_na(x) or is_na(y) else _m.pow(x, y))
register("math.min",   lambda *xs: NA if any(is_na(v) for v in xs) else min(xs))
register("math.max",   lambda *xs: NA if any(is_na(v) for v in xs) else max(xs))
register("math.sign",  _wrap1(lambda x: (x > 0) - (x < 0)))
