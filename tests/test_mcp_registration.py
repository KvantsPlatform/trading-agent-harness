"""Smoke test: the MCP server registers the expected tool surface.

Skips cleanly while the harness_mcp slice has not landed yet
(pytest.importorskip). Discovers the FastMCP instance on
``harness_mcp.server`` (direct attribute or a ``create_server``/``get_server``/
``build_server`` factory) and asserts the core tool names are registered.
"""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp")
server_mod = pytest.importorskip("harness_mcp.server")

# The core tools every agent integration relies on (subset of the full S9
# surface — additions are fine, removals should break this test).
EXPECTED_TOOLS = {
    "whoami",
    "get_node_catalog",
    "describe_node",
    "list_templates",
    "get_template",
    "create_strategy",
    "list_strategies",
    "get_strategy",
    "set_graph",
    "validate_strategy",
    "run_backtest",
    "run_walk_forward",
    "run_gates",
    "export_pine",
    "import_pine",
    "creation_affordances",
    "creation_compile_recipe",
    "creation_score",
    "creation_benchmark",
}


def _find_server():
    # Factory functions first (fresh instance, no side effects on the module).
    for factory_name in ("create_server", "get_server", "build_server"):
        factory = getattr(server_mod, factory_name, None)
        if callable(factory):
            return factory()
    # Fall back to a module-level FastMCP-like instance.
    for attr in vars(server_mod).values():
        if hasattr(attr, "list_tools") and not isinstance(attr, type):
            return attr
    raise AssertionError(
        "no MCP server found on harness_mcp.server "
        "(expected create_server()/get_server()/build_server() or a module-level instance)"
    )


def _tool_names(server) -> set[str]:
    result = asyncio.run(server.list_tools())
    tools = getattr(result, "tools", result)  # ListToolsResult or plain list
    names = set()
    for tool in tools:
        names.add(getattr(tool, "name", None) or tool["name"])
    return names


def test_expected_tools_registered():
    names = _tool_names(_find_server())
    missing = EXPECTED_TOOLS - names
    assert not missing, f"MCP server missing expected tools: {sorted(missing)}"


def test_tools_have_descriptions():
    server = _find_server()
    result = asyncio.run(server.list_tools())
    tools = getattr(result, "tools", result)
    undocumented = [
        getattr(t, "name", "?")
        for t in tools
        if not (getattr(t, "description", None) or "").strip()
    ]
    assert not undocumented, f"MCP tools without descriptions: {undocumented}"
