"""MCP prompts for common harness workflows.

Adapted from the product's ``backend/app/mcp/prompts.py``: the deploy/live
and Alpaca-backfill prompts are product-only and dropped; references to MCP
resources (``kvants://node-catalog``) become tool calls (``get_node_catalog``)
because the harness registers no resources. A creation-gym loop prompt is
added since recipes are the fastest authoring path for agents.
"""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP


def register(mcp: FastMCP) -> None:
    @mcp.prompt(name="harness:design-strategy")
    def design_strategy(description: str, asset: str = "BTC/USDT:USDT", timeframe: str = "4h") -> str:
        return (
            "Design and build a trading strategy from this request. "
            "First call get_node_catalog to learn the available nodes, then "
            "create a saved strategy (create_strategy), add and wire all "
            "required nodes (add_node / wire_nodes / set_node_param), run "
            "validate_strategy until ok=true, and run a backtest "
            "(run_backtest). Then run run_walk_forward and run_gates before "
            "reporting results, and record what you learned with "
            "append_brain_note. "
            f"Asset: {asset}. Timeframe: {timeframe}. Request: {description}"
        )

    @mcp.prompt(name="harness:diagnose-backtest")
    def diagnose_backtest(strategy_id: int) -> str:
        return (
            f"Diagnose strategy {strategy_id}. Fetch it with get_strategy, read its "
            "brain (get_brain), run validate_strategy, re-run run_backtest, and "
            "study metrics, validation_gate, and zero_trade_diagnosis. Propose "
            "concrete graph changes (specific nodes/params), apply the best one "
            "with set_node_param or wire_nodes, re-backtest to confirm, and log "
            "the outcome with append_brain_note."
        )

    @mcp.prompt(name="harness:explain-strategy")
    def explain_strategy(strategy_id: int) -> str:
        return (
            f"Explain strategy {strategy_id}. Fetch the graph with get_strategy and "
            "the node specs with describe_node, then summarize the signal path, "
            "risk controls, position sizing, last backtest quality, and any "
            "obvious failure modes or missing safeguards."
        )

    @mcp.prompt(name="harness:port-pine-script")
    def port_pine_script(pine_script: str, name: str = "Imported Pine Strategy") -> str:
        return (
            "Port this TradingView Pine script into a strategy graph. Call "
            "import_pine with the script (save=true), review summary.reasons and "
            "summary.rejected for anything that did not map, run "
            "validate_strategy and run_backtest on the result, and finally "
            "export_pine to compare the round-trip against the original. "
            f"Strategy name: {name}.\n\n"
            f"```pine\n{pine_script}\n```"
        )

    @mcp.prompt(name="harness:creation-loop")
    def creation_loop(goal: str, iterations: int = 5) -> str:
        return (
            f"Run a budgeted strategy-creation loop ({iterations} iterations) "
            f"toward this goal: {goal}\n\n"
            "Each iteration:\n"
            "  1. creation_affordances — (first iteration only) learn the recipe "
            "shape and tunable dimensions.\n"
            "  2. creation_compile_recipe — author a recipe variant and compile "
            "it to a graph.\n"
            "  3. validate_strategy on the graph; fix and recompile if needed.\n"
            "  4. run_backtest, then creation_score on the returned metrics.\n"
            "  5. Keep the best-scoring candidate so far; mutate one dimension "
            "at a time for the next iteration.\n\n"
            "After the loop: persist the winner with create_strategy, run "
            "run_walk_forward + run_gates(gate='all') on it, and write a summary "
            "of what worked and what failed with append_brain_note. Report the "
            "final score, gate results, and the losing variants you discarded."
        )
