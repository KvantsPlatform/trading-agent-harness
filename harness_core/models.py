"""Minimal SQLAlchemy models for the standalone harness.

Column definitions are copied verbatim from the product's
``backend/app/models/__init__.py`` for exactly the tables harness code touches.
Differences from the product models (deliberate, per extraction plan):

- Foreign keys / relationships to product-only tables (``users``, ``pods``,
  ``strategy_versions``) are replaced with plain nullable Integer columns.
- ``APIKey`` secret hashing uses stdlib SHA-256 instead of argon2 — harness
  API keys are 256-bit random tokens, so a fast hash is cryptographically
  sufficient and avoids the argon2-cffi dependency.
- ``init_db()`` runs ``Base.metadata.create_all`` lazily on first session.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets as _secrets
import threading
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, Numeric, String, Text, create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from harness_core.config import DATABASE_URL

# Exact-decimal type for money/quantity columns on the runtime ledger tables.
# ``asdecimal=False`` returns Python floats (so the runtime's float math is
# unchanged) while Postgres stores NUMERIC — IEEE-754 Float can't represent
# decimal cents exactly, which drifts a real-money ledger over many fills.
_MONEY = Numeric(asdecimal=False)

_is_sqlite = DATABASE_URL.startswith("sqlite")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
    pool_pre_ping=not _is_sqlite,
)

_SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
_db_init_lock = threading.Lock()
_db_initialized = False


class Base(DeclarativeBase):
    pass


def init_db() -> None:
    """Create all harness tables (idempotent, thread-safe)."""
    global _db_initialized
    if _db_initialized:
        return
    with _db_init_lock:
        if not _db_initialized:
            Base.metadata.create_all(bind=engine)
            _db_initialized = True


def SessionLocal() -> Session:
    """Session factory; ensures tables exist on first use."""
    init_db()
    return _SessionFactory()


class Strategy(Base):
    __tablename__ = "strategies"

    id = Column(Integer, primary_key=True, index=True)
    # Plain integer in the harness (no product users/pods tables).
    user_id = Column(Integer, nullable=True, index=True)
    pod_id = Column(Integer, nullable=True, index=True)
    name = Column(String(200), nullable=False)
    description = Column(Text, default="")
    graph_json = Column(Text, nullable=False)
    meta_json = Column(Text, default="{}")
    brain_md = Column(Text, default="")
    brain_version = Column(Integer, default=0)
    stage = Column(String(32), default="hypothesis", server_default="done", nullable=False)
    tier = Column(String(16), default="balanced", server_default="balanced", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    # 'ui' counts toward the 10-strategy cap; 'mcp' / 'template' bypass.
    source = Column(String(16), nullable=False, default="ui", server_default="ui")
    # Provenance + last-backtest summary metrics, persisted on the row so a
    # strategies comparison table renders in one query.
    origin = Column(String(32), nullable=True)
    last_bt_sharpe = Column(Float, nullable=True)
    last_bt_win_rate = Column(Float, nullable=True)
    last_bt_max_dd = Column(Float, nullable=True)
    last_bt_total_return = Column(Float, nullable=True)
    last_bt_n_trades = Column(Integer, nullable=True)
    last_bt_start = Column(String(20), nullable=True)
    last_bt_end = Column(String(20), nullable=True)
    last_bt_at = Column(DateTime, nullable=True)

    def graph(self) -> dict[str, Any]:
        return json.loads(self.graph_json)

    def meta(self) -> dict[str, Any]:
        return json.loads(self.meta_json or "{}")

    def graph_metadata(self) -> dict[str, Any]:
        metadata = self.graph().get("metadata")
        return dict(metadata) if isinstance(metadata, dict) else {}

    def strategy_metadata(self) -> dict[str, Any]:
        from harness_core.strategy_metadata import extract_graph_metadata

        return extract_graph_metadata(self.graph()).to_semantic_dict()


class BrainEvent(Base):
    __tablename__ = "brain_events"

    id = Column(Integer, primary_key=True, index=True)
    strategy_id = Column(Integer, nullable=False, index=True)
    timestamp = Column(DateTime, default=datetime.utcnow)
    kind = Column(String(40), nullable=False)
    title = Column(String(300), nullable=False)
    body = Column(Text, default="")
    data_json = Column(Text, default="{}")

    def data(self) -> dict[str, Any]:
        return json.loads(self.data_json or "{}")


class LearningSnapshot(Base):
    """Append-only snapshot of a learning-loop report.

    Each row captures a point-in-time summary of drift / cost / decay
    checks plus the recommended action. Indexed by strategy_id +
    snapshot_at for quick retrieval of the most-recent assessments.
    The full report JSON is preserved for detail rendering.
    """

    __tablename__ = "learning_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    strategy_id = Column(Integer, nullable=False, index=True)
    snapshot_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    status = Column(String(30), nullable=False)        # PASS | WARNING | FAIL | INSUFFICIENT_DATA
    recommendation = Column(String(80), nullable=False)  # hold | monitor | recalibrate_costs | investigate_drift | pause_or_reduce | reoptimize | collect_more_telemetry
    enforced_action = Column(String(80), default="allow_new_entries", server_default="allow_new_entries", nullable=False)
    entries_blocked = Column(Boolean, default=False, server_default="false", nullable=False)
    report_json = Column(Text, nullable=False, default="{}")

    def report(self) -> dict[str, Any]:
        return json.loads(self.report_json or "{}")


class StrategyResearchArtifact(Base):
    __tablename__ = "strategy_research_artifacts"

    id = Column(Integer, primary_key=True, index=True)
    strategy_id = Column(Integer, nullable=False, index=True)
    graph_hash = Column(String(80), nullable=False, index=True)
    source = Column(String(40), nullable=False)
    hypothesis_id = Column(Integer, nullable=True)
    backtest_run_id = Column(String(120), nullable=True)
    walk_forward_run_id = Column(String(120), nullable=True)
    modeled_cost_bps = Column(Float, nullable=True)
    modeled_slippage_bps = Column(Float, nullable=True)
    expected_return_pct = Column(Float, nullable=True)
    rolling_sharpes_json = Column(Text, default="[]")
    accepted_params_json = Column(Text, default="{}")
    regime_assumptions_json = Column(Text, default="{}")
    status = Column(String(30), default="accepted", nullable=False)
    created_by = Column(String(120), default="system", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    def rolling_sharpes(self) -> list[float]:
        return json.loads(self.rolling_sharpes_json or "[]")

    def accepted_params(self) -> dict[str, Any]:
        return json.loads(self.accepted_params_json or "{}")

    def regime_assumptions(self) -> dict[str, Any]:
        return json.loads(self.regime_assumptions_json or "{}")


class LearningReoptimizationRun(Base):
    __tablename__ = "learning_reoptimization_runs"

    id = Column(Integer, primary_key=True, index=True)
    strategy_id = Column(Integer, nullable=False, index=True)
    reason = Column(String(120), nullable=False)
    status = Column(String(30), default="submitted", nullable=False)
    sweep_run_id = Column(String(120), nullable=True)
    walk_forward_run_id = Column(String(120), nullable=True)
    champion_artifact_id = Column(Integer, nullable=True)
    candidate_artifact_id = Column(Integer, nullable=True)
    initiated_by = Column(String(120), default="user", nullable=False)
    result_json = Column(Text, default="{}")
    submitted_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)

    def result(self) -> dict[str, Any]:
        return json.loads(self.result_json or "{}")


class StrategyDeployment(Base):
    __tablename__ = "strategy_deployments"

    id = Column(Integer, primary_key=True, index=True)
    deployment_id = Column(String(80), nullable=False, unique=True, index=True)
    strategy_id = Column(Integer, nullable=False, index=True)
    strategy_version = Column(Integer, default=1)
    venue = Column(String(40), nullable=False)
    mode = Column(String(20), nullable=False)
    api_key = Column(String(80), default="")
    config_json = Column(Text, default="{}")
    container_id = Column(String(120), default="")
    status = Column(String(30), default="pending")
    research_artifact_id = Column(Integer, nullable=True, index=True)
    graph_hash = Column(String(80), nullable=True, index=True)
    learning_status = Column(String(30), default="UNASSESSED", server_default="UNASSESSED", nullable=False)
    learning_recommendation = Column(String(80), default="collect_more_telemetry", server_default="collect_more_telemetry", nullable=False)
    entries_blocked = Column(Boolean, default=False, server_default="false", nullable=False)
    deployed_at = Column(DateTime, default=datetime.utcnow)
    paused_at = Column(DateTime, nullable=True)
    killed_at = Column(DateTime, nullable=True)
    last_heartbeat = Column(DateTime, nullable=True)
    last_kill_report_json = Column(Text, default="{}")
    # Immutable snapshot of the strategy graph at deploy time.  The runner
    # uses THIS instead of the live Strategy.graph_json so that later edits
    # to the strategy do not affect an already-running deployment.
    graph_snapshot_json = Column(Text, nullable=True)
    # Records which exact version was deployed (plain integer in the harness).
    deployed_version_id = Column(Integer, nullable=True)
    # Runtime worker tracking (set when deploy spawns a runner subprocess).
    worker_pid = Column(Integer, nullable=True)
    last_runtime_log = Column(Text, default="")
    # Manual operator override. NULL = no pending force order.
    pending_force_order = Column(String(10), nullable=True)  # "long" | "short" | NULL
    pending_force_order_at = Column(DateTime, nullable=True)

    def config(self) -> dict[str, Any]:
        return json.loads(self.config_json or "{}")

    def graph_snapshot(self) -> dict[str, Any] | None:
        """Return the frozen graph, or None when deploying pre-snapshot rows."""
        if self.graph_snapshot_json:
            return json.loads(self.graph_snapshot_json)
        return None

    def last_kill_report(self) -> dict[str, Any]:
        return json.loads(self.last_kill_report_json or "{}")


class RuntimeFill(Base):
    """One row per fill (entry or exit). Append-only history."""
    __tablename__ = "runtime_fills"

    id = Column(Integer, primary_key=True, index=True)
    deployment_id = Column(String(80), nullable=False, index=True)
    symbol = Column(String(60), nullable=False)
    side = Column(String(10), nullable=False)  # "buy" | "sell" — the order action
    # The position this fill BELONGS to — on an ENTRY the opened side, on a
    # CLOSE the side being closed (NOT the resulting flat). So (side, direction)
    # means different things on entries vs closes; consumers MUST branch on
    # `is_close`:  entry → (buy, long)/(sell, short);  close → (sell, long)/(buy, short).
    direction = Column(String(10), nullable=False)  # "long" | "short" — see note above
    quantity = Column(_MONEY, default=0.0)
    price = Column(_MONEY, default=0.0)
    expected_price = Column(_MONEY, nullable=True)
    notional_usd = Column(_MONEY, default=0.0)
    fee_usd = Column(_MONEY, default=0.0)
    pnl_usd = Column(_MONEY, default=0.0)  # 0 for entries; realised pnl for exits
    reason = Column(String(40), default="")  # "signal" | "stop_loss" | "take_profit" | "kill" | …
    venue_order_id = Column(String(120), default="")
    order_type = Column(String(40), default="")
    regime = Column(String(40), default="")
    is_close = Column(Boolean, default=False, server_default="false", nullable=False)
    bar_time = Column(DateTime, nullable=False)  # time of the bar that triggered the fill
    submitted_at = Column(DateTime, default=datetime.utcnow)


class RuntimeEquityPoint(Base):
    """Equity / drawdown curve sampled per bar by the runtime worker."""
    __tablename__ = "runtime_equity_points"

    id = Column(Integer, primary_key=True, index=True)
    deployment_id = Column(String(80), nullable=False, index=True)
    timestamp = Column(DateTime, nullable=False)
    equity = Column(Float, default=0.0)
    cash = Column(Float, default=0.0)
    unrealized_pnl = Column(Float, default=0.0)
    drawdown_pct = Column(Float, default=0.0)


class MCPJob(Base):
    __tablename__ = "mcp_jobs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(80), nullable=False, unique=True, index=True)
    user_id = Column(String(64), nullable=False, index=True)
    kind = Column(String(80), nullable=False)
    status = Column(String(40), nullable=False, default="completed")
    result_json = Column(Text, default="{}")
    error_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    cancelled_at = Column(DateTime, nullable=True)

    def result(self) -> dict[str, Any]:
        return json.loads(self.result_json or "{}")

    def error(self) -> dict[str, Any]:
        return json.loads(self.error_json or "{}")


class APIKey(Base):
    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(64), nullable=False, index=True)
    label = Column(String(128), nullable=False)
    hash = Column(String(255), nullable=False)
    prefix = Column(String(16), nullable=False, unique=True, index=True)
    scopes_json = Column(Text, nullable=False, default="[]")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    revoked_at = Column(DateTime, nullable=True)

    @staticmethod
    def generate_plaintext() -> str:
        # 32 bytes -> 43 chars urlsafe; total length ~50.
        return f"sk-harness-{_secrets.token_urlsafe(32)}"

    @staticmethod
    def hash_secret(plaintext: str) -> str:
        # SHA-256 of a 256-bit random token — no slow hash needed.
        return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()

    @staticmethod
    def verify_secret(plaintext: str, hashed: str) -> bool:
        candidate = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
        return hmac.compare_digest(candidate, hashed or "")

    def scopes(self) -> list[str]:
        return json.loads(self.scopes_json)
