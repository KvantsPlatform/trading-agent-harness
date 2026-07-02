"""Indicator mapping rules for the Pine importer.

Each ``ta.*`` call is registered through :mod:`harness_core.pine_importer.mapping_table`
and returns a :class:`MappingResult` describing the target standard node.
"""
from __future__ import annotations

from harness_core.pine_importer.mapping_table import register_pattern, MappingResult
from harness_core.pine_parser.ast_nodes import Ident, Literal


def _arg_value(arg):
    if isinstance(arg, Literal):
        return arg.value
    if isinstance(arg, Ident):
        return arg.name
    return arg


def _two_arg_indicator(node_type: str):
    """Build a rule for ``ta.X(source, period)``-style indicators."""
    def rule(call):
        return MappingResult(
            node_type=node_type,
            params={"period": _arg_value(call.args[1])},
            input_handles={"source": call.args[0]},
        )
    return rule


register_pattern("ta.sma")(_two_arg_indicator("indicator-sma"))
register_pattern("ta.ema")(_two_arg_indicator("indicator-ema"))
register_pattern("ta.rma")(_two_arg_indicator("indicator-rma"))
register_pattern("ta.wma")(_two_arg_indicator("indicator-wma"))
register_pattern("ta.vwma")(_two_arg_indicator("indicator-vwma"))
register_pattern("ta.rsi")(_two_arg_indicator("indicator-rsi"))


@register_pattern("ta.macd")
def _macd(call):
    return MappingResult(
        node_type="indicator-macd",
        params={
            "fast": _arg_value(call.args[1]),
            "slow": _arg_value(call.args[2]),
            "signal": _arg_value(call.args[3]),
        },
        input_handles={"source": call.args[0]},
    )


@register_pattern("ta.bb")
def _bb(call):
    return MappingResult(
        node_type="indicator-bb",
        params={"period": _arg_value(call.args[1]), "mult": _arg_value(call.args[2])},
        input_handles={"source": call.args[0]},
    )


@register_pattern("ta.atr")
def _atr(call):
    return MappingResult(
        node_type="indicator-atr",
        params={"period": _arg_value(call.args[0])},
    )


@register_pattern("ta.adx")
def _adx(call):
    return MappingResult(
        node_type="indicator-adx",
        params={"period": _arg_value(call.args[0])},
    )


@register_pattern("ta.supertrend")
def _supertrend(call):
    return MappingResult(
        node_type="indicator-supertrend",
        params={
            "factor": _arg_value(call.args[0]),
            "atr_length": _arg_value(call.args[1]),
        },
    )


register_pattern("ta.hma")(_two_arg_indicator("indicator-hma"))
register_pattern("ta.dema")(_two_arg_indicator("indicator-dema"))
register_pattern("ta.tema")(_two_arg_indicator("indicator-tema"))
register_pattern("ta.cci")(_two_arg_indicator("indicator-cci"))
register_pattern("ta.mfi")(_two_arg_indicator("indicator-mfi"))
register_pattern("ta.roc")(_two_arg_indicator("indicator-roc"))
register_pattern("ta.mom")(_two_arg_indicator("indicator-momentum"))


@register_pattern("ta.wpr")
def _williams_r(call):
    return MappingResult(
        node_type="indicator-williams-r",
        params={"period": _arg_value(call.args[0])},
    )


@register_pattern("ta.stoch")
def _stoch(call):
    return MappingResult(
        node_type="indicator-stoch",
        params={
            "k_period": _arg_value(call.args[2]) if len(call.args) > 2 else 14,
            "d_period": _arg_value(call.args[3]) if len(call.args) > 3 else 3,
        },
    )
