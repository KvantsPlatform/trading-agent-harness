"""Signal mapping rules for the Pine importer.

Maps Pine order action calls to signal nodes in the standard catalog.
"""
from __future__ import annotations

from harness_core.pine_importer.mapping_table import register_pattern, MappingResult
from harness_core.pine_parser.ast_nodes import MemberAccess


@register_pattern("strategy.entry")
def _entry(call):
    # Second positional argument is direction: strategy.long | strategy.short
    direction = "long"
    if len(call.args) >= 2:
        a = call.args[1]
        if isinstance(a, MemberAccess) and a.member in ("long", "short"):
            direction = a.member
    when = call.kwargs.get("when")
    return MappingResult(
        node_type=f"signal-entry-{direction}",
        params={
            "id": call.args[0].value if call.args else "",
            "pine_command": "strategy.entry",
        },
        input_handles={"trigger": when} if when else {},
    )


@register_pattern("strategy.order")
def _order(call):
    direction = "long"
    if len(call.args) >= 2:
        a = call.args[1]
        if isinstance(a, MemberAccess) and a.member in ("long", "short"):
            direction = a.member
    when = call.kwargs.get("when")
    return MappingResult(
        node_type=f"signal-entry-{direction}",
        params={
            "id": call.args[0].value if call.args else "",
            "pine_command": "strategy.order",
        },
        input_handles={"trigger": when} if when else {},
    )


@register_pattern("strategy.close")
def _close(call):
    when = call.kwargs.get("when")
    return MappingResult(
        node_type="signal-exit",
        params={
            "id": call.args[0].value if call.args else "",
            "pine_command": "strategy.close",
        },
        input_handles={"trigger": when} if when else {},
    )


@register_pattern("strategy.exit")
def _exit(call):
    # Price brackets are wired by mapper._add_execution_chain so they don't
    # masquerade as market exit signals.
    return MappingResult(
        node_type="signal-exit",
        params={
            "id": call.args[0].value if call.args else "",
            "pine_command": "strategy.exit",
        },
    )
