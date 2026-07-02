"""Condition mapping rules for the Pine importer (crossover/crossunder/cross)."""
from __future__ import annotations

from harness_core.pine_importer.mapping_table import register_pattern, MappingResult


def _cross_rule(node_type: str):
    def rule(call):
        return MappingResult(
            node_type=node_type,
            input_handles={"fast": call.args[0], "slow": call.args[1]},
        )
    return rule


register_pattern("ta.crossover")(_cross_rule("condition-crossover"))
register_pattern("ta.crossunder")(_cross_rule("condition-crossunder"))
register_pattern("ta.cross")(_cross_rule("condition-cross"))
