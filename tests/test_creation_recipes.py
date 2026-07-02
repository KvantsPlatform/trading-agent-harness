from harness_core.compiler.compiler import compile_graph
from harness_core.compiler.validator import validate_graph
from harness_core.engine.creation.recipes import compile_recipe


def _assert_valid_graph(graph: dict, strategy_id: str) -> None:
    validate_graph(graph)
    compiled = compile_graph(graph, strategy_id=strategy_id)
    assert compiled.strategy_id == strategy_id


def test_compile_mean_reversion_recipe_to_valid_graph():
    graph = compile_recipe({
        "family": "mean_reversion",
        "asset": "BTC/USDT:USDT",
        "timeframe": "1h",
        "side": "long",
        "rsi_period": 14,
        "entry_level": 30,
        "size_pct": 5,
        "stop_loss_pct": 3,
        "take_profit_pct": 6,
    })

    _assert_valid_graph(graph, "creation_mean_reversion")
    node_types = {node["type"] for node in graph["nodes"]}
    assert {"price-feed", "rsi", "threshold-cross", "entry-long", "fixed-percentage", "stop-loss", "take-profit", "market-order"}.issubset(node_types)


def test_compile_trend_following_recipe_to_valid_graph():
    graph = compile_recipe({
        "family": "trend_following",
        "asset": "ETH/USDT:USDT",
        "timeframe": "4h",
        "side": "long",
        "fast_period": 12,
        "slow_period": 48,
        "size_pct": 4,
        "stop_loss_pct": 4,
        "trailing_stop_pct": 2,
    })

    _assert_valid_graph(graph, "creation_trend_following")
    node_types = {node["type"] for node in graph["nodes"]}
    assert {"price-feed", "ema", "crossover", "entry-long", "fixed-percentage", "stop-loss", "trailing-stop", "market-order"}.issubset(node_types)


def test_compile_recipe_rejects_identical_crossover_periods():
    try:
        compile_recipe({"family": "trend_following", "fast_period": 20, "slow_period": 20})
    except ValueError as exc:
        assert "fast_period and slow_period must differ" in str(exc)
    else:
        raise AssertionError("expected identical EMA periods to be rejected")
