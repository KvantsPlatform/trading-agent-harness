from harness_core.engine.pine_interp.dispatch import register
from harness_core.engine.pine_interp.values import is_na, NA

register("nz", lambda v, d=0: d if is_na(v) else v)
register("na", lambda v: is_na(v))
register("fixnan", lambda v, d=0: d if is_na(v) else v)
register("bar_index", lambda ctx=None: ctx.bar_index if ctx else 0)
register("syminfo.tickerid", lambda: "")  # placeholder; injected from data feed in engine integration


def _input_default(default=None, *args, **kwargs):
    return default


for _name in (
    "input.int",
    "input.float",
    "input.bool",
    "input.string",
    "input.color",
    "input.source",
    "input.timeframe",
    "input.symbol",
    "input.session",
):
    register(_name, _input_default)
