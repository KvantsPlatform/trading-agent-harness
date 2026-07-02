"""Test configuration for the standalone trading-agent harness.

Environment isolation happens at conftest IMPORT time — before pytest imports
any test module that does ``import harness_core.*``. ``harness_core.config``
binds DATA_DIR / DATABASE_URL when it is first imported, so the temp-dir env
vars must already be in force at that moment; a session fixture would run too
late.

No product fixtures live here: no FastAPI app, no user/auth seeding, no
StrategyTemplate rows.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import pytest

HARNESS_ROOT = Path(__file__).resolve().parent.parent
if str(HARNESS_ROOT) not in sys.path:
    sys.path.insert(0, str(HARNESS_ROOT))

# Isolated writable roots — never touch ~/.trading-agent-harness of the
# developer running the suite.
_TMP = Path(tempfile.mkdtemp(prefix="harness_test_session_"))
os.environ["HARNESS_DATA_DIR"] = str(_TMP / "data")
os.environ["HARNESS_DATABASE_URL"] = f"sqlite:///{_TMP / 'test.db'}"

# Default every test to the seeded synthetic OHLCV generator so nothing hits a
# real exchange. Individual tests may still override / unset this.
os.environ.setdefault("KVANTS_FORCE_SYNTHETIC", "1")


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "slow: marks a test as slow-running (deselect with '-m \"not slow\"')"
    )


@pytest.fixture
def minimal_runnable_graph():
    """A minimal but complete strategy graph that compiles + backtests cleanly.

    Pairs with KVANTS_FORCE_SYNTHETIC=1 to avoid hitting real exchanges in
    tests.
    """
    return {
        "schema_version": "1.0.0",
        "nodes": [
            {
                "id": "pf",
                "type": "price-feed",
                "position": {"x": 0, "y": 0},
                "data": {"params": {"asset": "BTC/USDT:USDT", "timeframe": "1h", "exchange": "okx"}},
            },
            {
                "id": "rsi1",
                "type": "rsi",
                "position": {"x": 220, "y": 0},
                "data": {"params": {"period": 14, "source_field": "close"}},
            },
            {
                "id": "th",
                "type": "threshold-cross",
                "position": {"x": 440, "y": 0},
                "data": {"params": {"level": 30, "direction": "crosses_below"}},
            },
            {
                "id": "el",
                "type": "entry-long",
                "position": {"x": 660, "y": 0},
                "data": {"params": {}},
            },
            {
                "id": "ps",
                "type": "portfolio-state",
                "position": {"x": 660, "y": 160},
                "data": {"params": {}},
            },
            {
                "id": "fp",
                "type": "fixed-percentage",
                "position": {"x": 880, "y": 80},
                "data": {"params": {"size_pct": 2, "leverage": 1}},
            },
            {
                "id": "sl",
                "type": "stop-loss",
                "position": {"x": 1100, "y": 80},
                "data": {"params": {"distance": 3, "type": "fixed_pct"}},
            },
            {
                "id": "mo",
                "type": "market-order",
                "position": {"x": 1320, "y": 80},
                "data": {"params": {"slippage_bps": 5}},
            },
        ],
        "edges": [
            {"id": "e1", "source": "pf", "sourceHandle": "ohlcv", "target": "rsi1", "targetHandle": "source"},
            {"id": "e2", "source": "rsi1", "sourceHandle": "rsi", "target": "th", "targetHandle": "value"},
            {"id": "e3", "source": "th", "sourceHandle": "signal", "target": "el", "targetHandle": "trigger"},
            {"id": "e4", "source": "el", "sourceHandle": "signal", "target": "fp", "targetHandle": "signal"},
            {"id": "e5", "source": "ps", "sourceHandle": "portfolio", "target": "fp", "targetHandle": "portfolio"},
            {"id": "e6", "source": "fp", "sourceHandle": "order", "target": "sl", "targetHandle": "order"},
            {"id": "e7", "source": "pf", "sourceHandle": "ohlcv", "target": "sl", "targetHandle": "price"},
            {"id": "e8", "source": "sl", "sourceHandle": "guarded", "target": "mo", "targetHandle": "order"},
        ],
    }
