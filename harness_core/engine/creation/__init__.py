"""Agentic strategy creation gym.

This package is intentionally pure: it does not depend on user state or live
market data. Agents use it to turn compact recipes into valid Kvants graphs
and to benchmark creation quality against deterministic planted-edge cases.
"""

from harness_core.engine.creation.affordance import build_affordance_map
from harness_core.engine.creation.benchmark import run_creation_benchmark
from harness_core.engine.creation.recipes import compile_recipe
from harness_core.engine.creation.scoring import score_candidate

__all__ = [
    "build_affordance_map",
    "compile_recipe",
    "run_creation_benchmark",
    "score_candidate",
]

