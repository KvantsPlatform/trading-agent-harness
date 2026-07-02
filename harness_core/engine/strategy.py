from __future__ import annotations

from decimal import Decimal
from typing import Any

from nautilus_trader.config import StrategyConfig
try:
    from nautilus_trader.indicators.average.ema import ExponentialMovingAverage
    from nautilus_trader.indicators.average.moving_average import MovingAverageType
    from nautilus_trader.indicators.average.sma import SimpleMovingAverage
    from nautilus_trader.indicators.atr import AverageTrueRange
    from nautilus_trader.indicators.bollinger_bands import BollingerBands
    from nautilus_trader.indicators.dm import DirectionalMovement
    from nautilus_trader.indicators.macd import MovingAverageConvergenceDivergence
    from nautilus_trader.indicators.obv import OnBalanceVolume
    from nautilus_trader.indicators.rsi import RelativeStrengthIndex
    from nautilus_trader.indicators.stochastics import Stochastics
    from nautilus_trader.indicators.vwap import VolumeWeightedAveragePrice
except ModuleNotFoundError:
    from nautilus_trader.indicators.averages import (
        ExponentialMovingAverage,
        MovingAverageType,
        SimpleMovingAverage,
    )
    from nautilus_trader.indicators.momentum import RelativeStrengthIndex, Stochastics
    from nautilus_trader.indicators.trend import (
        DirectionalMovement,
        MovingAverageConvergenceDivergence,
    )
    from nautilus_trader.indicators.volatility import AverageTrueRange, BollingerBands
    from nautilus_trader.indicators.volume import OnBalanceVolume, VolumeWeightedAveragePrice
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import (
    OrderSide,
    OrderType,
    PositionSide,
    TimeInForce,
    TrailingOffsetType,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy

from harness_core.compiler.compiler import CompiledStrategy, var_name
from harness_core.engine.data_loader import TIMEFRAME_MINUTES
from harness_core.engine.pine_runtime import pine_bar_runtime_values


class CompiledKvantsStrategyConfig(StrategyConfig, frozen=True):
    """Config pickled + shipped to the strategy. NautilusTrader requires frozen msgspec struct."""

    compiled_json: str
    instrument_id: str
    bar_type: str


class CompiledKvantsStrategy(Strategy):
    """Interprets a CompiledStrategy IR against NautilusTrader bar events.

    The SAME class runs in BacktestEngine and TradingNode — that's the point of
    NautilusTrader. The IR is passed via config (serialised as JSON) so the
    strategy is fully state-serialisable for WAL/recovery.
    """

    def __init__(self, config: CompiledKvantsStrategyConfig) -> None:
        super().__init__(config)
        import json
        from collections import deque

        self._ir_dict: dict[str, Any] = json.loads(config.compiled_json)
        self.instrument_id: InstrumentId = InstrumentId.from_str(config.instrument_id)
        self.bar_type: BarType = BarType.from_str(config.bar_type)

        self._indicator_instances: dict[str, Any] = {}
        self._strength_history: dict[str, list[float]] = {}
        self._manual_indicator_ids: set[str] = set()
        self._vars: dict[str, float] = {}
        self._bool_vars: dict[str, bool] = {}
        self._prev_bool_vars: dict[str, bool] = {}
        self._prev_scalar_vars: dict[str, float | None] = {}
        self._last_bar: Bar | None = None

        max_lookback = 200
        for n in self._ir_dict.get("indicators", []):
            params = n.get("params", {})
            for key in ("period", "window", "slow"):
                if key in params:
                    max_lookback = max(max_lookback, int(params[key]) + 5)
        self._bar_history: deque[Bar] = deque(maxlen=max_lookback)

        self._cooldown_state: dict[str, int] = {}
        self._confirmation_state: dict[str, list[bool]] = {}
        self._st_state: dict[str, dict[str, float | bool]] = {}
        self._trail_hwm: float | None = None
        self._trail_lwm: float | None = None
        self._trail_active: bool = False

        for n in self._ir_dict.get("indicators", []):
            t = n["type"]
            if t in {"realised-volatility", "supertrend", "formula", "volume-sma", "signal-strength",
                     "rma", "wma", "vwma", "hma", "dema", "tema", "cci", "mfi", "williams-r",
                     "roc", "momentum", "keltner-channel", "donchian-channel", "highest-lowest",
                     "linear-regression", "standard-deviation"}:
                self._manual_indicator_ids.add(n["id"])
                self._indicator_instances[n["id"]] = _ManualIndicator()
            else:
                self._indicator_instances[n["id"]] = self._make_indicator(n)

        for name, val in (self._ir_dict.get("constants") or {}).items():
            self._vars[name] = float(val)

        self._entry_side: OrderSide | None = None
        self._stop_loss_price: float | None = None
        self._take_profit_price: float | None = None
        self._pine_orders_by_id: dict[str, list[Any]] = {}

        self.position_log: list[dict[str, Any]] = []
        self._position_seq: int = 0
        self._open_position_id: int | None = None
        self._open_position_meta: dict[str, Any] = {}
        self._mark_history: list[dict[str, Any]] = []
        # When a flip-position close fires (see _manage_position), record the
        # direction to reverse INTO. The reverse entry opens once the close
        # fills and the book is flat (next bar). Capturing it here makes the
        # reversal robust to momentary triggers (e.g. crossover) that may no
        # longer be set by the time _check_entries runs — matching the live
        # runner, which closes + reverses same-bar off the same signal read.
        self._pending_flip_direction: str | None = None
        self._pending_flip_signal_id: str | None = None

        # ─── Execution diagnostics ─────────────────────────────────────
        # Counters that explain WHY a strategy might end up with 0 trades
        # or where the execution diverges from the graph's intent.
        #
        # Three layers:
        #   * bars_total   — every on_bar tick, BEFORE warmup gate. The
        #                    delta (bars_total - bars_seen) is the
        #                    indicator warmup window. Without this split,
        #                    "0 signal fires" can't be distinguished from
        #                    "indicators never warmed up because the data
        #                    window was shorter than the EMA period."
        #   * bars_seen    — every bar POST warmup (i.e. _check_entries
        #                    actually got to evaluate signals).
        #   * signal_fired — per-signal-node count of trigger=True bars.
        #
        # Entry block reasons each pin one specific `continue` in
        # _check_entries, so the operator can tell which gate dropped the
        # signal. Exit counters mirror this on the close side so an
        # operator can also verify that exits fire the way the graph
        # specifies (SL vs TP vs signal vs time-exit ratio).
        #
        # Order-reject/deny counters cover the silent-drop case: if
        # Nautilus refuses the order (insufficient margin, qty below min
        # lot after our quantization passed), without a handler the
        # `_open_position_id` would stay set forever and the strategy
        # would silently halt trading. Surfaced in run_backtest's metrics.
        self._diag_bars_total: int = 0
        self._diag_bars_seen: int = 0
        # `bars_in_position` and `bars_warmup_only` decompose the
        # `bars_total - bars_seen` gap into its two distinct causes:
        #
        #   bars_warmup_only — indicators weren't ready yet (legitimate)
        #   bars_in_position — entry-eval was skipped because the
        #                      portfolio was already in a position
        #                      (legitimate, but very different signal)
        #
        # Pre-fix the engine surfaced a single `warmup_bars` metric
        # that conflated both, leading to confusing diagnoses like
        # "5,965 warmup bars on a 21-bar warmup window" — actually
        # the 5,965 was almost entirely in-position bars from a
        # strategy holding for 48 hours per trade.
        self._diag_bars_in_position: int = 0
        self._diag_bars_warmup_only: int = 0
        self._diag_signal_fired: dict[str, int] = {}    # signal_node_id → count of bars trigger was True
        self._diag_entry_attempts: int = 0              # signal fired AND not already in position
        self._diag_blocked_already_in_position: int = 0
        self._diag_blocked_qty_zero: int = 0
        # Granular breakdown of *why* qty was 0. Each of these is the
        # specific sub-condition inside `_compute_size` that returned
        # 0.0 — the aggregate `_diag_blocked_qty_zero` stays for
        # back-compat with the older zero_trade_diagnosis path.
        self._diag_blocked_qty_zero_reasons: dict[str, int] = {}
        self._diag_blocked_instrument_missing: int = 0
        self._diag_blocked_quantity_decimal_zero: int = 0
        self._diag_entries_submitted: int = 0
        self._diag_rejected_orders: int = 0             # Nautilus rejected an entry after submit
        self._diag_denied_orders: int = 0               # Pre-submit entry denial (e.g. risk-engine veto)
        self._diag_exit_rejected_orders: int = 0        # Reduce-only exit rejected/canceled after close
        self._diag_exit_denied_orders: int = 0          # Pre-submit denial for an exit order

        # Exit counters — symmetry with entry side. Each exit pathway
        # increments one. If the user asks "did my SL fire as designed?"
        # the answer is: `exit_stop_loss / trade_count` is the SL rate.
        self._diag_exit_stop_loss: int = 0
        self._diag_exit_take_profit: int = 0
        self._diag_exit_signal: int = 0
        self._diag_exit_time_exit: int = 0
        self._diag_exit_flip: int = 0                   # closed to reverse a flip-position
        self._diag_exit_max_dd: int = 0                 # closed by max-drawdown-limit
        self._diag_exit_other: int = 0                  # safety net for unrecognised reasons

        # ─── Risk-rule state ───────────────────────────────────────────
        # max-drawdown-limit / max-exposure / max-positions were defined
        # in the catalog and emitted by the LLM, but the engine never
        # read them — silently dropped at runtime (finding 4 in the
        # LLM-to-IR fidelity audit). These fields track the peak/HWM
        # so the in-engine implementation below can fire.
        self._peak_equity: float = 0.0       # set on first bar with equity > 0
        self._halted_by_max_dd: bool = False # set when max-dd-limit fires
        self._reduce_size_mult: float = 1.0  # 0.5 after "reduce_50pct" action
        self._diag_blocked_max_dd: int = 0   # signals that fired while halted
        self._diag_blocked_max_exposure: int = 0  # entries capped by max-exposure

        # Forensic counters surfaced when telemetry shows 100% time-exit
        # despite the priority fix at de3dd15. If non-zero, the SL/TP
        # check at the top of _manage_position is being bypassed somehow
        # — either by an undeployed binary, a state bug, or wonky bar
        # data. Surfaced in metrics.exit_diagnostic so the audit panel
        # immediately shows it.
        self._diag_time_exit_but_sl_would_have_fired: int = 0
        self._diag_time_exit_but_tp_would_have_fired: int = 0
        # Pending-fill window: bars where Nautilus's is_flat returns
        # True but our _open_position_id is set (i.e. order submitted
        # but fill not yet cached). Pre-fix the is_flat branch would
        # wipe SL/TP in this window. Now the guard preserves state.
        # If this counter is non-zero on a strategy whose exits used
        # to all be time-exits, the fix is engaging on that strategy.
        self._diag_pending_fill_state_preserved: int = 0
        # Close-fill window: symmetric bug on the CLOSE side. After
        # _close_position calls Nautilus's close_position() the close
        # order is submitted async — fill happens on the next bar.
        # Pre-guard, the next bar's _manage_position would still see
        # the position as open (Nautilus cache lag) and could re-enter
        # the exit-signal branch, calling close_position AGAIN on the
        # same physical position. This produced spurious _diag_exit_*
        # counts and a chance of a duplicate close order routing to
        # the venue in live mode. The _close_in_flight guard makes
        # subsequent _close_position calls a no-op until on_order_filled
        # confirms the close (or until 5 bars elapse — failsafe so
        # a dropped fill event doesn't permanently jam the strategy).
        self._close_in_flight: bool = False
        self._close_in_flight_bars: int = 0
        self._diag_close_in_flight_blocked: int = 0
        self._diag_close_in_flight_timeout: int = 0
        # Snapshotted position_id at _close_position() time, so the
        # subsequent order_filled log entry can still reference the
        # trade it just closed (state was wiped synchronously inside
        # _close_position; without this snapshot the exit-fill log
        # entry would show position_id=None and the operator couldn't
        # correlate the fill with the entry).
        self._last_closed_position_id: int | None = None
        # Formula-eval failures and other silent fallbacks. Bug pattern:
        # the formula node wraps eval() in try/except and sets the
        # output to 0.0 on any failure. 0.0 is a legitimate value (it
        # passes `is not None` checks downstream), so the failure is
        # invisible. This counter exposes how often the fallback fires.
        self._diag_formula_eval_errors: int = 0
        # Realised-volatility / supertrend / volume-sma silently return
        # without writing the output var when bar history is too short.
        # Downstream `compare a > b` then evaluates the missing key as
        # 0.0 (`_vars.get(var, 0.0)`) producing spurious signals. This
        # counter pins how often any manual-indicator skipped a bar.
        self._diag_manual_indicator_skips: dict[str, int] = {}
        # Volatility-scaled TP recomputes EVERY BAR while in position,
        # overwriting any LLM-modified take-profit. The flag below lets
        # _llm_decision_review pin a TP so the recompute respects it.
        # `tp_locked_by_llm` is stored in _open_position_meta because
        # it's per-position state, not strategy-level.

        # ─── LLM decision-review state ─────────────────────────────────
        # The `llm-decision-review` node (if present in the graph) runs
        # an LLM sanity-check on every entry decision, just before the
        # order is submitted. It can approve, block, or modify (qty /
        # SL / TP). The node is OFF for backtest by default — the LLM
        # calls add ~1-3s per entry and rack up cost. Live mode runs
        # by default. See `app/ai/decision_review.py` for the bridge.
        self._llm_review_api_key: str | None = None
        # External callers (backtest router, live runtime) inject the
        # user's BYOK key after instantiation so it doesn't pollute
        # the IR/config. Without a key the LLM call errors-fall-back
        # to approve-as-is, counted in `_diag_llm_review_errored`.
        self._llm_review_run_mode: str = "live"   # "live" or "backtest"
        self._llm_review_call_count: int = 0      # enforced against max_calls_per_run
        self._diag_llm_review_called: int = 0     # LLM call attempted
        self._diag_llm_review_approved: int = 0   # LLM said approve (or fell back)
        self._diag_llm_review_blocked: int = 0    # LLM said block, entry skipped
        self._diag_llm_review_modified: int = 0   # LLM returned modifications
        self._diag_llm_review_errored: int = 0    # LLM call failed → fell back to approve
        self._diag_llm_review_budget_hit: int = 0 # hit max_calls_per_run → auto-approve

        # ─── Pine-custom interpreter dispatch (Task 14.2) ───────────────
        # For each `pine-custom` node carried in compiled.customs, hold a
        # `CustomNodeInterpreter` keyed by node_id. The per-bar dispatch
        # below calls eval(bar_data) in topological order so downstream
        # standard nodes can read the custom node's output via the same
        # `_vars` / `_bool_vars` variable bus that catalog indicators
        # write into.
        self._custom_interpreters: dict[str, Any] = {}
        self._custom_node_stats: dict[str, dict[str, Any]] = {}

        # ─── Multi-feed master-clock alignment (Pine importer Step 4) ─
        # When a strategy has more than one price-feed (e.g. a 5m entry
        # signal with a 1h trend filter from request.security), the
        # master bar_type drives the engine clock and lower-frequency
        # feeds carry forward their last-closed bar values until a new
        # bar arrives. The backtest layer injects these post-init:
        #
        #   _aligned_feed_frames[feed_id]: pd.DataFrame indexed by the
        #     master clock with each non-master feed's last-closed
        #     OHLCV at every master timestamp (merge_asof + ffill).
        #
        #   _feed_advance_idx[feed_id]: list[int] of length == master
        #     bar count. Each entry is the lower-TF feed's "current
        #     closed bar index" at that master timestamp. Consecutive
        #     entries with the same index mean the lower-TF feed is
        #     between bars — indicators sourced from it should NOT
        #     advance their internal state on those master bars.
        #
        #   _master_feed_id: the feed_id whose data drives Nautilus.
        #
        # All three default to None / empty until injected — when
        # missing or there's only one feed, the engine behaves exactly
        # as it did before this change (no behavior delta for single-TF
        # strategies). See `_apply_multi_feed_alignment` for the
        # per-bar dispatch that consumes these attributes.
        from collections import deque as _deque
        self._aligned_feed_frames: dict[str, Any] = {}
        self._feed_advance_idx: dict[str, list[int]] = {}
        self._master_feed_id: str | None = None
        # Funding-rate feeds (World-2 carry): node_id -> pd.Series of funding rate
        # forward-filled onto the master bar clock. Injected post-init by the engine;
        # published as a `funding` scalar each bar so conditions can read it.
        self._funding_frames: dict[str, Any] = {}
        # Per-feed bar histories — analogous to `_bar_history` but
        # populated from the aligned per-feed frames so non-master
        # indicators can compute on their feed's TRUE bars (not the
        # forward-filled master-clock projection).
        self._bar_history_by_feed: dict[str, "_deque"] = {}
        self._last_advance_idx_by_feed: dict[str, int] = {}
        # Per-feed manual indicator instances. When `source_var`
        # references a non-master feed, the engine recomputes the
        # indicator manually each time the source feed advances. This
        # is the routing layer that lets one indicator node track its
        # source feed's clock rather than the master.
        self._per_feed_indicator_state: dict[str, dict[str, Any]] = {}
        # Map var_name(feed_id, "ohlcv") → feed_id, populated lazily on
        # first call to _resolve_feed_for_var so we don't reparse the
        # IR each bar.
        self._ohlcv_var_to_feed_id: dict[str, str] = {}
        # Master-clock cursor (set on each on_bar from bar.ts_event).
        self._master_clock_cursor: int = 0
        # Diagnostic: count of bars where multi-feed alignment ran.
        self._diag_multi_feed_bars_aligned: int = 0
        # Diagnostic: per-feed count of NEW-closed-bar advances (vs
        # carry-forward bars). Higher-frequency feeds should advance
        # every master bar; lower-frequency feeds advance every N bars.
        self._diag_feed_advance_counts: dict[str, int] = {}
        # Import lazily so engine init stays cheap for graphs without
        # custom nodes (the pine_parser + lowering modules add ~10ms
        # import-time on cold paths).
        customs_list = self._ir_dict.get("customs") or []
        if customs_list:
            from harness_core.engine.pine_interp.interpreter import CustomNodeInterpreter
            import harness_core.engine.pine_interp.builtins.ta  # noqa: F401 — registers ta.* dispatch
            for c in customs_list:
                cid = c.get("node_id") or c.get("id")
                if not cid:
                    continue
                snippet = c.get("pine_snippet") or ""
                signature = c.get("signature") or {}
                inputs = signature.get("inputs") or []
                outputs = signature.get("outputs") or []
                try:
                    self._custom_interpreters[cid] = CustomNodeInterpreter(
                        node_id=cid,
                        snippet=snippet,
                        inputs=inputs,
                        outputs=outputs,
                    )
                except Exception as e:
                    # Parser / lowering failure at construction time —
                    # record it so the test/audit can see "custom node
                    # X couldn't be instantiated" instead of the engine
                    # silently dropping the node. The dispatch below
                    # checks for missing interpreters and counts those
                    # bars as failures.
                    self._custom_node_stats[cid] = {
                        "bars_evaluated": 0,
                        "failures": {type(e).__name__: 1},
                        "construct_error": str(e),
                    }
                    continue
                self._custom_node_stats[cid] = {
                    "bars_evaluated": 0,
                    "failures": {},
                    "input_vars": c.get("input_vars") or {},
                    "outputs": [o.get("name") for o in outputs if isinstance(o, dict)],
                }

    def on_start(self) -> None:
        instrument = self.cache.instrument(self.instrument_id)
        if instrument is None:
            self.log.error(f"Instrument {self.instrument_id} not in cache")
            return
        for nid, ind in self._indicator_instances.items():
            if nid not in self._manual_indicator_ids:
                self.register_indicator_for_bars(self.bar_type, ind)
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar: Bar) -> None:
        # bars_total includes warmup bars; bars_seen (incremented later in
        # _check_entries) does not. The delta is the warmup window. Without
        # this split, `bars_seen=0` is indistinguishable between "no data
        # arrived" and "indicators never warmed up" — different fixes.
        self._diag_bars_total += 1
        self._last_bar = bar
        self._bar_history.append(bar)

        # Multi-feed master-clock alignment: publishes per-feed OHLCV
        # scalars to `_vars` and advances per-feed bar histories. No-op
        # for single-feed strategies (master == only feed).
        self._apply_multi_feed_alignment(bar)

        # Funding-rate feeds (World-2 carry): publish the forward-filled funding
        # rate at this bar as a `funding` scalar so condition nodes can read it.
        # No-op unless the graph has a funding-rate-feed node.
        if self._funding_frames:
            import pandas as pd
            _fts = pd.Timestamp(bar.ts_event, unit="ns", tz="UTC")
            for _fnid, _fseries in self._funding_frames.items():
                try:
                    _fval = _fseries.get(_fts)
                    if _fval is not None and not pd.isna(_fval):
                        self._vars[var_name(_fnid, "funding")] = float(_fval)
                except Exception:  # noqa: BLE001
                    pass

        # CLOSE-FILL TIMEOUT FAILSAFE: in_flight should clear on the next
        # bar's fill event. If 5 bars elapse without a close-fill landing,
        # something went wrong upstream (dropped event, venue race) — we
        # force-clear so the strategy isn't permanently jammed. The
        # counter surfaces in metrics so the operator can see when this
        # failsafe engaged (= sign of a real Nautilus / venue issue).
        if self._close_in_flight:
            self._close_in_flight_bars += 1
            if self._close_in_flight_bars > 5:
                self._close_in_flight = False
                self._close_in_flight_bars = 0
                self._diag_close_in_flight_timeout += 1

        for n in self._ir_dict.get("indicators", []):
            if n["id"] in self._manual_indicator_ids:
                self._compute_manual_indicator(n)
                continue
            # Multi-feed routing: indicators wired to a NON-master feed
            # must compute against that feed's bar history, not the
            # master clock that Nautilus subscribes to. Use the manual
            # per-feed path; skip the Nautilus-registered indicator
            # instance (which is being fed master-feed bars and would
            # produce values at the wrong frequency).
            src_feed = self._resolve_indicator_source_feed(n)
            if (
                src_feed is not None
                and src_feed != self._master_feed_id
                and self._aligned_feed_frames
            ):
                self._compute_per_feed_indicator(n, src_feed)
                continue
            ind_inst = self._indicator_instances.get(n["id"])
            if ind_inst is None or not ind_inst.initialized:
                # Indicator still in warmup — skip the rest of the bar.
                # bars_total was already incremented above so the
                # operator can see how many bars were lost to warmup.
                # bars_warmup_only is the CLEAN warmup count — bars
                # we skipped purely because indicators weren't ready,
                # distinct from bars we skipped because we were already
                # in a position.
                self._diag_bars_warmup_only += 1
                return
            self._read_indicator(n, ind_inst)

        self._update_customs()
        self._update_conditions()
        self._update_logic_gates()

        # Apply max-drawdown-limit BEFORE manage_position so the
        # close_all action can close on the same bar a new DD threshold
        # is crossed. Without this the position would hang until the
        # NEXT bar's normal SL/TP/signal check.
        self._apply_max_dd_rules(bar)
        self._process_pine_order_actions(bar)

        self._manage_position(bar)
        if self.portfolio.is_flat(self.instrument_id):
            self._check_entries(bar)
        else:
            # We have an open position — _check_entries was skipped
            # this bar. Count it so the audit can decompose the
            # `bars_total - bars_seen` gap into "in position" vs
            # "in warmup" rather than lumping them together as
            # generic "warmup_bars".
            self._diag_bars_in_position += 1

        for k, v in list(self._bool_vars.items()):
            self._prev_bool_vars[k] = v
        for k, v in list(self._vars.items()):
            self._prev_scalar_vars[k] = v

    def on_stop(self) -> None:
        self.cancel_all_orders(self.instrument_id)
        self.close_all_positions(self.instrument_id)

    def on_order_filled(self, event) -> None:  # noqa: ANN001 — Nautilus event union
        try:
            from nautilus_trader.model.events import OrderFilled
        except ImportError:
            return
        if not isinstance(event, OrderFilled):
            return
        bar = self._last_bar
        if bar is None:
            return
        side_name = event.order_side.name.lower() if hasattr(event, "order_side") else ""
        last_qty = float(event.last_qty.as_decimal()) if hasattr(event, "last_qty") else 0.0
        last_px = float(event.last_px.as_decimal()) if hasattr(event, "last_px") else float(bar.close)
        commission = 0.0
        try:
            commission = float(event.commission.as_decimal())
        except Exception:
            commission = 0.0
        # Classify entry-fill vs close-fill.
        #
        # First attempt (May 2026) keyed off `event.order_side != self._entry_side`
        # — but `_close_position` wipes `_entry_side` to None synchronously
        # BEFORE this handler fires for the close-fill, so the check would
        # always evaluate False on the close side. Net result: `_close_in_flight`
        # never cleared, and the 5-bar timeout failsafe fired every single
        # trade (`close_in_flight_timeout: 260` on a 260-trade run). Symptom
        # surfaced in user telemetry on first deploy.
        #
        # Corrected logic: rely on `_close_in_flight` alone — once it's True,
        # the strategy is exclusively waiting for the matching close-fill
        # (entry-fills happen before `_close_in_flight` ever flips on). So
        # any fill that arrives while the flag is set is, by construction,
        # the close-fill. No need to inspect event.order_side at all.
        log_pid = self._open_position_id
        is_close_fill = bool(self._close_in_flight)
        is_native_exit_fill = (
            not is_close_fill
            and bool(self._open_position_meta.get("native_exit_protected"))
            and self._entry_side is not None
            and hasattr(event, "order_side")
            and event.order_side != self._entry_side
        )
        if is_close_fill:
            # Preserve the closed trade's position_id for the log line
            # even though _close_position already zeroed our state.
            # `_last_closed_position_id` is set there so we can recover.
            log_pid = self._last_closed_position_id or log_pid
            self._close_in_flight = False
            self._close_in_flight_bars = 0
        self._log_event(
            "order_filled",
            bar,
            price=last_px,
            position_id=log_pid,
            detail=f"filled {side_name} {last_qty:.6f} @ ${last_px:.2f}",
            quantity=last_qty,
            commission=round(commission, 4),
        )
        if is_native_exit_fill:
            self._finalize_native_exit_fill(event, bar, last_px, last_qty)
            return
        if is_close_fill:
            return

        # Recompute SL/TP from the ACTUAL fill price. In backtest with
        # Nautilus's synchronous bar-close fill this equals bar.close —
        # no functional change. In live trading the fill price routinely
        # diverges from the bar.close used at submit-time (latency, slippage,
        # next-bar-open fill). Without this recompute, the configured
        # "2% stop loss" would mean "2% from the bar I submitted on" rather
        # than "2% from where I actually filled" — silently wrong by tens
        # of bps. `sl_locked` guards against double-applying on partial
        # fills or follow-up events.
        if (
            self._open_position_meta
            and self._entry_side is not None
            and hasattr(event, "order_side")
            and event.order_side == self._entry_side
            and not self._open_position_meta.get("sl_locked")
            and last_px > 0
        ):
            direction = self._open_position_meta.get("direction")
            if direction in {"long", "short"}:
                new_sl = self._compute_stop(direction, last_px)
                new_tp = self._compute_tp(direction, last_px, new_sl)
                self._stop_loss_price = new_sl
                self._take_profit_price = new_tp
                self._open_position_meta["entry_price"] = last_px
                self._open_position_meta["stop_loss"] = new_sl
                self._open_position_meta["take_profit"] = new_tp
                self._open_position_meta["sl_locked"] = True
                self._submit_post_fill_exit_orders(bar, last_px, last_qty)

    def on_order_rejected(self, event) -> None:  # noqa: ANN001 — Nautilus event union
        """Clear the ghost-position state when Nautilus rejects an order.

        Without this handler, `_open_position_id` stays set after a rejected
        submit (it was assigned optimistically at submit time in
        `_check_entries`), and every subsequent entry attempt is silently
        blocked by `_diag_blocked_already_in_position`. The strategy
        appears to halt trading after the first rejection — no error, no
        log line, just dead silence.

        Common rejection reasons in real backtests:
          * notional > available margin (aggressive sizing)
          * quantity below the exchange's minimum lot size
          * instrument not in the engine cache (timing race)
        """
        try:
            from nautilus_trader.model.events import OrderRejected
        except ImportError:
            return
        if not isinstance(event, OrderRejected):
            return
        reason = str(getattr(event, "reason", "unknown"))
        if self._is_exit_order_event(event):
            self._diag_exit_rejected_orders += 1
            self._log_order_rejection_event("exit_order_rejected", event, reason)
            return
        self._diag_rejected_orders += 1
        self._reset_after_rejection("order_rejected", reason)

    def on_order_denied(self, event) -> None:  # noqa: ANN001 — Nautilus event union
        """Same as `on_order_rejected`, but for pre-submit risk-engine
        denials (the order never reaches the venue). Without clearing the
        ghost position, the strategy hangs identically to the rejected case.
        """
        try:
            from nautilus_trader.model.events import OrderDenied
        except ImportError:
            return
        if not isinstance(event, OrderDenied):
            return
        reason = str(getattr(event, "reason", "unknown"))
        if self._is_exit_order_event(event):
            self._diag_exit_denied_orders += 1
            self._log_order_rejection_event("exit_order_denied", event, reason)
            return
        self._diag_denied_orders += 1
        self._reset_after_rejection("order_denied", reason)

    def _event_order_tags(self, event: Any) -> set[str]:
        client_order_id = getattr(event, "client_order_id", None)
        if client_order_id is None:
            return set()
        try:
            order = self.cache.order(client_order_id)
        except Exception:
            return set()
        return {str(tag) for tag in (getattr(order, "tags", None) or [])}

    def _is_exit_order_event(self, event: Any) -> bool:
        tags = self._event_order_tags(event)
        return bool(tags.intersection({"PINE_EXIT", "STOP_LOSS", "TAKE_PROFIT", "TRAILING_STOP"}))

    def _log_order_rejection_event(self, event_type: str, event: Any, reason: str) -> None:
        if self._last_bar is None:
            return
        tags = sorted(self._event_order_tags(event))
        detail = f"Kvants Backtester {event_type.replace('_', ' ')}: {reason}"
        if tags:
            detail = f"{detail} tags={','.join(tags)}"
        self._log_event(event_type, self._last_bar, detail=detail)

    def _reset_after_rejection(self, event_type: str, reason: str) -> None:
        """Shared reset path for OrderRejected / OrderDenied. Clears the
        in-memory open position so the next bar's `_check_entries` can
        proceed; logs the rejection for the timeline view."""
        self._open_position_id = None
        self._open_position_meta = {}
        self._entry_side = None
        self._stop_loss_price = None
        self._take_profit_price = None
        self._pine_orders_by_id.clear()
        if self._last_bar is not None:
            self._log_event(
                event_type,
                self._last_bar,
                detail=f"Kvants Backtester {event_type.replace('_', ' ')}: {reason}",
            )

    def _log_event(self, event_type: str, bar: Bar, **fields: Any) -> None:
        entry: dict[str, Any] = {
            "timestamp": self._bar_iso(bar),
            "event": event_type,
            "equity": round(self._equity_now(), 4),
        }
        entry.update(fields)
        self.position_log.append(entry)

    def _bar_iso(self, bar: Bar) -> str:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(bar.ts_event / 1e9, tz=timezone.utc).isoformat()

    def _equity_now(self) -> float:
        try:
            account = self.portfolio.account(self.instrument_id.venue)
            if account is None:
                return 0.0
            bal = account.balance_total()
            return float(bal.as_decimal()) if bal else 0.0
        except Exception:
            return 0.0

    def _bars_per_year(self) -> float:
        """Annualization factor for per-bar statistics, derived from the
        primary (master) feed's timeframe.

        Realised-volatility and volatility-scaled TP previously hardcoded a
        4h-bar factor (365*24/4 = 2190), which mis-scaled vol on every other
        timeframe (2x too low on 1h, 2.45x too high on 1d). 365*24*60/240
        reproduces the old 2190 for 4h, so 4h strategies are unchanged.
        """
        minutes = 240
        try:
            feed_params = ((self._ir_dict.get("price_feeds") or [{}])[0].get("params") or {})
            tf = feed_params.get("timeframe")
            minutes = TIMEFRAME_MINUTES.get(tf, 240)
        except Exception:
            minutes = 240
        return 365 * 24 * 60 / minutes

    def _equity_with_mtm(self) -> float:
        """Equity including unrealised PnL on the open position.

        `_equity_now()` returns only the cash balance — it doesn't include
        the mark-to-market value of an open position. Result: max-drawdown-
        limit measured purely on realised equity treats a 30% open-position
        loss as zero drawdown until close. A trader watching the chart would
        see -30% on the equity meter; the engine wouldn't fire any halt
        rule until the loss is realized. This computes the true MTM equity.

        Used by `_apply_max_dd_rules` so the halt fires when the trader
        actually sees the drawdown, not when the cash settles.
        """
        cash = self._equity_now()
        if not self._open_position_meta or self._last_bar is None:
            return cash
        entry_px = float(self._open_position_meta.get("entry_price") or 0.0)
        qty = float(self._open_position_meta.get("quantity") or 0.0)
        direction = self._open_position_meta.get("direction")
        if entry_px <= 0 or qty <= 0 or direction not in {"long", "short"}:
            return cash
        close_px = float(self._last_bar.close)
        sign = 1.0 if direction == "long" else -1.0
        unrealized = (close_px - entry_px) * qty * sign
        return cash + unrealized

    def _resolve_indicator_source_feed(self, node: dict[str, Any]) -> str | None:
        """Return the feed_id this indicator is sourced from, or None.

        The compiler writes `node["source_var"] = var_name(feed_id, "ohlcv")`
        whenever an indicator's `source` handle is wired to a price-feed.
        We invert that mapping by walking the IR's price_feeds list
        once and caching the var→feed_id map on `_ohlcv_var_to_feed_id`.

        Returns None for indicators whose source isn't a price-feed
        (e.g. formula nodes wired to other indicators) — the caller
        treats None as "use the default master-feed path."
        """
        src_var = node.get("source_var")
        if not src_var:
            return None
        if not self._ohlcv_var_to_feed_id:
            for pf in self._ir_dict.get("price_feeds") or []:
                pf_id = pf.get("id")
                if pf_id:
                    self._ohlcv_var_to_feed_id[var_name(pf_id, "ohlcv")] = pf_id
        return self._ohlcv_var_to_feed_id.get(src_var)

    def _compute_per_feed_indicator(self, node: dict[str, Any], feed_id: str) -> None:
        """Compute an indicator manually from a non-master feed's bar history.

        Only called when `_apply_multi_feed_alignment` is active (i.e.
        the strategy declares multiple price-feeds). The bar history
        for `feed_id` only grows when that feed has a NEW closed bar,
        so the indicator advances at the correct frequency.

        Implementation note: we re-derive the value every master bar
        from the deque (rather than maintaining an incremental indicator
        instance per feed). This is simpler and avoids the Nautilus-
        indicator registration mismatch. The performance cost is bounded
        by the indicator's lookback period × master bar count, which is
        irrelevant for backtests (we already do O(lookback) manual
        computations elsewhere in `_compute_manual_indicator`).
        """
        nid = node["id"]
        t = node["type"]
        params = node.get("params") or {}
        history = self._bar_history_by_feed.get(feed_id)
        if history is None or len(history) == 0:
            # Lower-TF feed hasn't produced its first closed bar yet —
            # leave `_vars` untouched so downstream reads either see
            # the previous value (carried forward) or fall back to 0.0
            # via the standard `_vars.get(..., 0.0)` pattern. Counting
            # this as a "skip" so system_health can surface the warmup
            # cost in multi-feed strategies.
            self._diag_manual_indicator_skips[nid] = (
                self._diag_manual_indicator_skips.get(nid, 0) + 1
            )
            return

        closes = [float(b.close) for b in history]
        highs = [float(b.high) for b in history]
        lows = [float(b.low) for b in history]
        n = len(closes)

        if t == "sma":
            period = int(params.get("period", 20))
            if n < period:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            self._vars[var_name(nid, "sma")] = sum(closes[-period:]) / period

        elif t == "ema":
            period = int(params.get("period", 12))
            if n < period:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            alpha = 2.0 / (period + 1)
            # Seed from the simple average of the warmup window.
            ema = sum(closes[:period]) / period
            for c in closes[period:]:
                ema = alpha * c + (1 - alpha) * ema
            self._vars[var_name(nid, "ema")] = ema

        elif t == "rsi":
            period = int(params.get("period", 14))
            if n < period + 1:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            # Wilder smoothing — matches the master-feed RSI path
            # (Nautilus RSI is configured with ma_type=WILDER).
            deltas = [closes[i] - closes[i - 1] for i in range(1, n)]
            gains = [max(d, 0.0) for d in deltas]
            losses = [max(-d, 0.0) for d in deltas]
            avg_gain = sum(gains[:period]) / period
            avg_loss = sum(losses[:period]) / period
            for i in range(period, len(deltas)):
                avg_gain = (avg_gain * (period - 1) + gains[i]) / period
                avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            rs = avg_gain / max(avg_loss, 1e-9)
            rsi = 100 - 100 / (1 + rs)
            # Match _read_indicator's RSI normalisation:
            # Nautilus's `ind_inst.value` is 0..1; _read_indicator
            # multiplies by 100. Our manual RSI is already 0..100,
            # so we publish it as-is.
            self._vars[var_name(nid, "rsi")] = float(rsi)

        elif t == "atr":
            period = int(params.get("period", 14))
            if n < period + 1:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            trs: list[float] = []
            for i in range(1, n):
                tr = max(
                    highs[i] - lows[i],
                    abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]),
                )
                trs.append(tr)
            # Wilder smoothing.
            atr = sum(trs[:period]) / period
            for tr in trs[period:]:
                atr = (atr * (period - 1) + tr) / period
            self._vars[var_name(nid, "atr")] = float(atr)

        elif t == "bollinger-bands":
            period = int(params.get("period", 20))
            stdev_mult = float(params.get("std_dev", 2.0))
            if n < period:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            window = closes[-period:]
            mid = sum(window) / period
            var = sum((c - mid) ** 2 for c in window) / period
            sd = var ** 0.5
            upper = mid + stdev_mult * sd
            lower = mid - stdev_mult * sd
            self._vars[var_name(nid, "upper")] = float(upper)
            self._vars[var_name(nid, "middle")] = float(mid)
            self._vars[var_name(nid, "lower")] = float(lower)
            width = (upper - lower) / max(mid, 1e-9)
            self._vars[var_name(nid, "width")] = float(width)

        else:
            # Fallback: indicator type doesn't have a manual per-feed
            # implementation yet. Read the master-feed Nautilus instance
            # — this is wrong for multi-TF but at least non-fatal. Track
            # the skip so system_health flags it for the operator.
            ind_inst = self._indicator_instances.get(nid)
            if ind_inst is not None and ind_inst.initialized:
                self._read_indicator(node, ind_inst)
            else:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )

    def _apply_multi_feed_alignment(self, bar: Bar) -> None:
        """Publish per-feed OHLCV scalars and advance per-feed bar histories.

        For each declared price feed, look up the most-recently-closed
        bar's OHLCV at the current master clock and write the scalars
        into `_vars` keyed as `<feed_id>__close`, `<feed_id>__open`,
        `<feed_id>__high`, `<feed_id>__low`, `<feed_id>__volume`. Also
        keep `<feed_id>__ohlcv` (= close) for back-compat with the
        existing `_update_conditions` path which writes the same key
        each bar from the master close.

        When the lower-TF feed's `_feed_advance_idx[feed_id][cursor]`
        differs from the previous cursor's index, we append a fresh
        Bar object to `_bar_history_by_feed[feed_id]` — indicators
        sourced from that feed read this deque (not the master's).

        No-op when `_aligned_feed_frames` is empty (single-feed
        strategy, no injection done by the backtest layer) or when
        only one feed is declared. In that case the existing single-
        feed path (`_update_conditions` writing `<feed_id>__ohlcv`)
        is fully sufficient.
        """
        feeds = self._ir_dict.get("price_feeds") or []
        if not self._aligned_feed_frames or len(feeds) <= 1:
            return

        # Locate the current master-clock row by bar timestamp.
        master_id = self._master_feed_id or (feeds[0].get("id") if feeds else None)
        master_df = self._aligned_feed_frames.get(master_id) if master_id else None
        if master_df is None or master_df.empty:
            return

        import pandas as pd
        ts = pd.Timestamp(bar.ts_event, unit="ns", tz="UTC")
        try:
            cursor = int(master_df.index.get_indexer([ts], method="nearest")[0])
        except Exception:
            # Fall back to monotonic cursor — handles edge cases where
            # Nautilus's timestamp doesn't exactly match the master
            # index (synthetic data should always match).
            cursor = min(self._master_clock_cursor, len(master_df) - 1)
        if cursor < 0 or cursor >= len(master_df):
            return
        self._master_clock_cursor = cursor
        self._diag_multi_feed_bars_aligned += 1

        for pf in feeds:
            pf_id = pf.get("id")
            if not pf_id:
                continue
            aligned = self._aligned_feed_frames.get(pf_id)
            if aligned is None or aligned.empty or cursor >= len(aligned):
                continue
            row = aligned.iloc[cursor]
            o = float(row["open"])
            h = float(row["high"])
            lo = float(row["low"])
            c = float(row["close"])
            v = float(row["volume"])
            # Publish OHLCV scalars under each feed's namespace. The
            # `<id>__close` etc. keys mirror the convention used by
            # custom-node interpreters and let downstream nodes wired
            # to a specific feed read the right value. We also write
            # `<id>__ohlcv` (= close) which `_update_conditions` would
            # otherwise overwrite with the master close every bar —
            # this happens AFTER `_update_conditions`, see on_bar order.
            self._vars[var_name(pf_id, "open")] = o
            self._vars[var_name(pf_id, "high")] = h
            self._vars[var_name(pf_id, "low")] = lo
            self._vars[var_name(pf_id, "close")] = c
            self._vars[var_name(pf_id, "volume")] = v
            self._vars[var_name(pf_id, "ohlcv")] = c

            # Per-feed bar history: only append when the lower-TF feed
            # actually advanced to a new closed bar this master tick.
            adv_list = self._feed_advance_idx.get(pf_id) or []
            if cursor < len(adv_list):
                current_idx = int(adv_list[cursor])
                prev_idx = self._last_advance_idx_by_feed.get(pf_id)
                if current_idx != prev_idx and current_idx >= 0:
                    history = self._bar_history_by_feed.get(pf_id)
                    if history is None:
                        from collections import deque
                        # Same lookback budget as `_bar_history`.
                        history = deque(maxlen=self._bar_history.maxlen)
                        self._bar_history_by_feed[pf_id] = history
                    history.append(_SyntheticBar(
                        timestamp=ts,
                        open=o, high=h, low=lo, close=c, volume=v,
                    ))
                    self._last_advance_idx_by_feed[pf_id] = current_idx
                    self._diag_feed_advance_counts[pf_id] = (
                        self._diag_feed_advance_counts.get(pf_id, 0) + 1
                    )

    def _make_indicator(self, node: dict[str, Any]) -> Any:
        t = node["type"]
        params = node.get("params", {})
        if t == "sma":
            return SimpleMovingAverage(int(params.get("period", 20)))
        if t == "ema":
            return ExponentialMovingAverage(int(params.get("period", 12)))
        if t == "rsi":
            # NautilusTrader's default RSI uses EXPONENTIAL smoothing
            # (alpha = 2/(N+1)). The industry standard — TradingView's
            # `ta.rsi()`, MetaTrader, every quant textbook — is WILDER
            # smoothing (alpha = 1/N). With the default, kvants RSI
            # diverges from TradingView by 5-14 points on a typical
            # series, so threshold-cross conditions fire at completely
            # different bars than the user designing on TV expects.
            # Verified to match the pandas Wilder reference to machine
            # precision in tests/verify_engine_fidelity.py.
            return RelativeStrengthIndex(
                int(params.get("period", 14)),
                ma_type=MovingAverageType.WILDER,
            )
        if t == "atr":
            # Same default-MA bug: Nautilus's AverageTrueRange defaults
            # to SIMPLE moving average; textbook ATR is Wilder. Higher
            # cascading impact than RSI: ATR feeds atr-based-sizing,
            # trailing-stop, and volatility-target — wrong ATR means
            # wrong position size AND wrong stop distance.
            return AverageTrueRange(
                int(params.get("period", 14)),
                ma_type=MovingAverageType.WILDER,
            )
        if t == "bollinger-bands":
            return BollingerBands(int(params.get("period", 20)), float(params.get("std_dev", 2.0)))
        if t == "macd":
            return MovingAverageConvergenceDivergence(int(params.get("fast", 12)), int(params.get("slow", 26)))
        if t == "stochastic":
            return Stochastics(int(params.get("k_period", 14)), int(params.get("d_period", 3)))
        if t == "adx":
            # Same default-MA bug: DirectionalMovement defaults to
            # EXPONENTIAL smoothing; textbook ADX is Wilder. Trend
            # filters fire at the wrong bars without this fix.
            return DirectionalMovement(
                int(params.get("period", 14)),
                ma_type=MovingAverageType.WILDER,
            )
        if t == "vwap":
            return VolumeWeightedAveragePrice()
        if t == "obv":
            return OnBalanceVolume()
        if t == "volume-sma":
            return SimpleMovingAverage(int(params.get("period", 20)))
        if t in {"realised-volatility", "supertrend", "formula", "signal-strength",
                 "rma", "wma", "vwma", "hma", "dema", "tema", "cci", "mfi", "williams-r",
                 "roc", "momentum", "keltner-channel", "donchian-channel", "highest-lowest",
                 "linear-regression", "standard-deviation"}:
            return _ManualIndicator()
        raise ValueError(f"Unknown indicator type: {t}")

    def _read_indicator(self, node: dict[str, Any], ind_inst: Any) -> None:
        t = node["type"]
        nid = node["id"]
        if t == "bollinger-bands":
            self._vars[var_name(nid, "upper")] = float(ind_inst.upper)
            self._vars[var_name(nid, "middle")] = float(ind_inst.middle)
            self._vars[var_name(nid, "lower")] = float(ind_inst.lower)
            width = (float(ind_inst.upper) - float(ind_inst.lower)) / max(float(ind_inst.middle), 1e-9)
            self._vars[var_name(nid, "width")] = width
        elif t == "rsi":
            self._vars[var_name(nid, "rsi")] = float(ind_inst.value) * 100.0
        elif t == "macd":
            macd_val = float(ind_inst.value)
            sig_var = var_name(nid, "signal_line")
            prev_signal = self._vars.get(sig_var, macd_val)
            alpha = 2.0 / (int(node["params"].get("signal", 9)) + 1)
            new_signal = alpha * macd_val + (1 - alpha) * prev_signal
            self._vars[var_name(nid, "macd_line")] = macd_val
            self._vars[sig_var] = new_signal
            self._vars[var_name(nid, "histogram")] = macd_val - new_signal
        elif t == "stochastic":
            self._vars[var_name(nid, "k")] = float(ind_inst.value_k)
            self._vars[var_name(nid, "d")] = float(ind_inst.value_d)
        elif t == "adx":
            # Nautilus's DirectionalMovement exposes +DI/-DI (pos/neg) but its
            # `.value` is always 0 — it does NOT compute the ADX line. Reading
            # `.value` as ADX left every "adx > 25" filter permanently false
            # (the strategy never traded). Derive ADX ourselves: DX is the
            # scale-free directional spread 100*|+DI - -DI|/(+DI + -DI), and ADX
            # is its Wilder-smoothed average (kept stateful in self._vars).
            pos = float(ind_inst.pos)
            neg = float(ind_inst.neg)
            di_sum = pos + neg
            dx = 100.0 * abs(pos - neg) / di_sum if di_sum > 1e-12 else 0.0
            period = int(node["params"].get("period", 14))
            adx_var = var_name(nid, "adx")
            prev = self._vars.get(adx_var)
            adx = dx if prev is None else (prev * (period - 1) + dx) / period
            self._vars[adx_var] = adx
            self._vars[var_name(nid, "plus_di")] = pos
            self._vars[var_name(nid, "minus_di")] = neg
        elif t == "vwap":
            self._vars[var_name(nid, "vwap")] = float(ind_inst.value)
        elif t == "obv":
            self._vars[var_name(nid, "obv")] = float(ind_inst.value)
        else:
            out_name = {"sma": "sma", "ema": "ema", "atr": "atr"}[t]
            self._vars[var_name(nid, out_name)] = float(ind_inst.value)

    def _compute_manual_indicator(self, node: dict[str, Any]) -> None:
        t = node["type"]
        nid = node["id"]
        params = node.get("params", {})
        bars = list(self._bar_history)

        if t == "volume-sma":
            period = int(params.get("period", 20))
            if len(bars) < period:
                # Track the skip so system_health can warn "the volume-sma
                # node skipped 200 bars (bar history < period)". Downstream
                # `_vars.get(vol_sma_var, 0.0)` reads 0.0 silently — the
                # `> threshold` comparison then either always-fires or
                # never-fires depending on the threshold, but the
                # operator can't tell from the output why.
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            window = bars[-period:]
            avg_vol = sum(float(b.volume) for b in window) / period
            current_vol = float(bars[-1].volume)
            self._vars[var_name(nid, "vol_sma")] = avg_vol
            self._vars[var_name(nid, "vol_ratio")] = current_vol / max(avg_vol, 1e-9)

        elif t == "realised-volatility":
            window = int(params.get("window", 30))
            if len(bars) < window + 1:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            closes = [float(b.close) for b in bars[-(window + 1):]]
            returns = [closes[i + 1] / closes[i] - 1 for i in range(len(closes) - 1)]
            mean = sum(returns) / len(returns)
            var = sum((r - mean) ** 2 for r in returns) / len(returns)
            sd = var ** 0.5
            if params.get("annualise", True):
                bars_per_year = self._bars_per_year()
                sd *= bars_per_year ** 0.5
            self._vars[var_name(nid, "vol")] = sd

        elif t == "supertrend":
            period = int(params.get("period", 10))
            mult = float(params.get("multiplier", 3.0))
            if len(bars) < period + 1:
                self._diag_manual_indicator_skips[nid] = (
                    self._diag_manual_indicator_skips.get(nid, 0) + 1
                )
                return
            closes = [float(b.close) for b in bars[-(period + 1):]]
            highs = [float(b.high) for b in bars[-(period + 1):]]
            lows = [float(b.low) for b in bars[-(period + 1):]]
            trs = []
            for i in range(1, len(closes)):
                tr = max(
                    highs[i] - lows[i],
                    abs(highs[i] - closes[i - 1]),
                    abs(lows[i] - closes[i - 1]),
                )
                trs.append(tr)
            atr = sum(trs[-period:]) / min(len(trs), period)
            hl2 = (highs[-1] + lows[-1]) / 2
            upper = hl2 + mult * atr
            lower = hl2 - mult * atr
            state = self._st_state.setdefault(nid, {"final_upper": upper, "final_lower": lower, "trend": True})
            prev_close = closes[-2]
            final_upper = upper if upper < state["final_upper"] or prev_close > state["final_upper"] else state["final_upper"]
            final_lower = lower if lower > state["final_lower"] or prev_close < state["final_lower"] else state["final_lower"]
            close = closes[-1]
            trend = state["trend"]
            if close > final_upper:
                trend = True
            elif close < final_lower:
                trend = False
            state["final_upper"] = final_upper
            state["final_lower"] = final_lower
            state["trend"] = trend
            st_val = final_lower if trend else final_upper
            self._vars[var_name(nid, "supertrend")] = float(st_val)
            self._bool_vars[var_name(nid, "direction")] = bool(trend)

        elif t == "signal-strength":
            # Map any scalar value to [0, 1] strength.
            # Modes:
            #   absdev_from_mid : abs(value - mid) / max_deviation, capped at 1.0
            #     (RSI: mid=50, max_dev=50 → 0 at RSI=50, 1 at RSI=0 or RSI=100)
            #   linear_range    : (value - mid) / max_deviation, signed but clipped to [-1, 1] then abs'd
            #     (Same idea, used when input is already centered.)
            #   rolling_zscore  : abs(z-score over `lookback` bars), capped at 1.0 / (z=3 → 1.0)
            mode = params.get("mode", "absdev_from_mid")
            value_var = node.get("value_var")
            value = self._vars.get(value_var, 0.0) if value_var else 0.0
            mid = float(params.get("mid", 50))
            max_dev = float(params.get("max_deviation", 50)) or 1.0
            lookback = int(params.get("lookback", 20))
            if mode == "rolling_zscore":
                # Maintain a rolling history of this same input
                hist_key = var_name(nid, "_zhist")
                hist = self._strength_history.setdefault(hist_key, [])
                hist.append(float(value))
                if len(hist) > lookback:
                    hist[:] = hist[-lookback:]
                if len(hist) >= 5:
                    mean = sum(hist) / len(hist)
                    var = sum((x - mean) ** 2 for x in hist) / len(hist)
                    sd = var ** 0.5
                    z = abs(value - mean) / max(sd, 1e-9)
                    strength = min(z / 3.0, 1.0)
                else:
                    strength = 0.0
            else:
                deviation = abs(value - mid)
                strength = min(deviation / max_dev, 1.0)
            self._vars[var_name(nid, "strength")] = float(strength)

        elif t == "formula":
            from harness_core.compiler.sandbox import validate_formula

            expr = params.get("expression", "(a - b) / (a + b)")
            inputs = {
                "a": self._vars.get(node.get("a_var") or "", 0.0),
                "b": self._vars.get(node.get("b_var") or "", 0.0),
                "c": self._vars.get(node.get("c_var") or "", 0.0),
                "d": self._vars.get(node.get("d_var") or "", 0.0),
            }
            try:
                validate_formula(expr)
                import math

                safe_globals = {
                    "abs": abs,
                    "min": min,
                    "max": max,
                    "sqrt": math.sqrt,
                    "log": math.log,
                    "exp": math.exp,
                    "sin": math.sin,
                    "cos": math.cos,
                }
                result = eval(expr, {"__builtins__": {}}, {**inputs, **safe_globals})  # noqa: S307 — sandboxed
                self._vars[var_name(nid, "result")] = float(result)
            except Exception:
                # 0.0 is a legitimate value downstream (passes `is not
                # None` checks; `compare a > 0` evaluates False without
                # error), so a silently-failing formula produces stable
                # but wrong signals. Counter exposes failure rate so
                # system_health can flag "your formula has never once
                # evaluated successfully" instead of "your strategy
                # never triggers."
                self._diag_formula_eval_errors += 1
                self._vars[var_name(nid, "result")] = 0.0

        elif t == "rma":
            period = int(params.get("period", 14))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            val = float(getattr(bars[-1], sf, bars[-1].close))
            alpha = 1.0 / period
            state = self._st_state.setdefault(nid, {})
            prev = state.get("rma")
            if prev is None:
                window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
                state["rma"] = sum(window) / period
            else:
                state["rma"] = alpha * val + (1 - alpha) * prev
            self._vars[var_name(nid, "rma")] = state["rma"]

        elif t == "wma":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
            denom = period * (period + 1) / 2
            wma_val = sum(window[i] * (i + 1) for i in range(period)) / denom
            self._vars[var_name(nid, "wma")] = wma_val

        elif t == "vwma":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-period:]
            pv_sum = sum(float(getattr(b, sf, b.close)) * float(b.volume) for b in window)
            v_sum = sum(float(b.volume) for b in window)
            self._vars[var_name(nid, "vwma")] = pv_sum / max(v_sum, 1e-9)

        elif t == "hma":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            import math
            sqrt_p = max(int(math.sqrt(period)), 1)
            half_p = max(period // 2, 1)
            needed = period + sqrt_p
            if len(bars) < needed:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            values = [float(getattr(b, sf, b.close)) for b in bars[-needed:]]

            def _wma(data: list[float], n: int) -> float:
                d = n * (n + 1) / 2
                return sum(data[i] * (i + 1) for i in range(n)) / d

            diff_series: list[float] = []
            for j in range(sqrt_p):
                end = len(values) - sqrt_p + j + 1
                wma_half = _wma(values[end - half_p:end], half_p)
                wma_full = _wma(values[end - period:end], period)
                diff_series.append(2 * wma_half - wma_full)
            self._vars[var_name(nid, "hma")] = _wma(diff_series, sqrt_p)

        elif t == "dema":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            val = float(getattr(bars[-1], sf, bars[-1].close))
            alpha = 2.0 / (period + 1)
            state = self._st_state.setdefault(nid, {})
            if "ema1" not in state:
                window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
                state["ema1"] = sum(window) / period
                state["ema2"] = state["ema1"]
            else:
                state["ema1"] = alpha * val + (1 - alpha) * state["ema1"]
                state["ema2"] = alpha * state["ema1"] + (1 - alpha) * state["ema2"]
            self._vars[var_name(nid, "dema")] = 2 * state["ema1"] - state["ema2"]

        elif t == "tema":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            val = float(getattr(bars[-1], sf, bars[-1].close))
            alpha = 2.0 / (period + 1)
            state = self._st_state.setdefault(nid, {})
            if "ema1" not in state:
                window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
                sma_val = sum(window) / period
                state["ema1"] = sma_val
                state["ema2"] = sma_val
                state["ema3"] = sma_val
            else:
                state["ema1"] = alpha * val + (1 - alpha) * state["ema1"]
                state["ema2"] = alpha * state["ema1"] + (1 - alpha) * state["ema2"]
                state["ema3"] = alpha * state["ema2"] + (1 - alpha) * state["ema3"]
            self._vars[var_name(nid, "tema")] = 3 * state["ema1"] - 3 * state["ema2"] + state["ema3"]

        elif t == "cci":
            period = int(params.get("period", 20))
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-period:]
            tps = [(float(b.high) + float(b.low) + float(b.close)) / 3 for b in window]
            mean_tp = sum(tps) / period
            mean_dev = sum(abs(tp - mean_tp) for tp in tps) / period
            self._vars[var_name(nid, "cci")] = (tps[-1] - mean_tp) / max(mean_dev * 0.015, 1e-9)

        elif t == "mfi":
            period = int(params.get("period", 14))
            if len(bars) < period + 1:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-(period + 1):]
            pos_flow = 0.0
            neg_flow = 0.0
            for i in range(1, len(window)):
                tp_cur = (float(window[i].high) + float(window[i].low) + float(window[i].close)) / 3
                tp_prev = (float(window[i - 1].high) + float(window[i - 1].low) + float(window[i - 1].close)) / 3
                raw = tp_cur * float(window[i].volume)
                if tp_cur > tp_prev:
                    pos_flow += raw
                elif tp_cur < tp_prev:
                    neg_flow += raw
            ratio = pos_flow / max(neg_flow, 1e-9)
            self._vars[var_name(nid, "mfi")] = 100 - 100 / (1 + ratio)

        elif t == "williams-r":
            period = int(params.get("period", 14))
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-period:]
            hh = max(float(b.high) for b in window)
            ll = min(float(b.low) for b in window)
            close = float(bars[-1].close)
            self._vars[var_name(nid, "williams_r")] = ((hh - close) / max(hh - ll, 1e-9)) * -100

        elif t == "roc":
            period = int(params.get("period", 14))
            sf = params.get("source_field", "close")
            if len(bars) < period + 1:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            cur = float(getattr(bars[-1], sf, bars[-1].close))
            prev = float(getattr(bars[-(period + 1)], sf, bars[-(period + 1)].close))
            self._vars[var_name(nid, "roc")] = ((cur - prev) / max(abs(prev), 1e-9)) * 100

        elif t == "momentum":
            period = int(params.get("period", 10))
            sf = params.get("source_field", "close")
            if len(bars) < period + 1:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            cur = float(getattr(bars[-1], sf, bars[-1].close))
            prev = float(getattr(bars[-(period + 1)], sf, bars[-(period + 1)].close))
            self._vars[var_name(nid, "momentum")] = cur - prev

        elif t == "keltner-channel":
            ema_p = int(params.get("ema_period", 20))
            atr_p = int(params.get("atr_period", 10))
            mult = float(params.get("multiplier", 1.5))
            needed = max(ema_p, atr_p + 1)
            if len(bars) < needed:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            alpha = 2.0 / (ema_p + 1)
            state = self._st_state.setdefault(nid, {})
            close = float(bars[-1].close)
            if "ema" not in state:
                window = [float(b.close) for b in bars[-ema_p:]]
                state["ema"] = sum(window) / ema_p
            else:
                state["ema"] = alpha * close + (1 - alpha) * state["ema"]
            atr_window = bars[-(atr_p + 1):]
            trs = []
            for i in range(1, len(atr_window)):
                tr = max(
                    float(atr_window[i].high) - float(atr_window[i].low),
                    abs(float(atr_window[i].high) - float(atr_window[i - 1].close)),
                    abs(float(atr_window[i].low) - float(atr_window[i - 1].close)),
                )
                trs.append(tr)
            atr_val = sum(trs[-atr_p:]) / min(len(trs), atr_p)
            mid = state["ema"]
            self._vars[var_name(nid, "upper")] = mid + mult * atr_val
            self._vars[var_name(nid, "middle")] = mid
            self._vars[var_name(nid, "lower")] = mid - mult * atr_val

        elif t == "donchian-channel":
            period = int(params.get("period", 20))
            # Use the PRIOR `period` bars, excluding the current bar. A Donchian
            # breakout is "close breaks above the N-bar high" — if the window
            # includes the current bar, its own high is in the max, so the close
            # can never exceed `upper` and the breakout never fires (the Turtle
            # convention is the prior-bar high). Excluding the current bar makes
            # the channel a true prior-period envelope for both break and exit.
            if len(bars) < period + 1:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-period - 1:-1]
            upper = max(float(b.high) for b in window)
            lower = min(float(b.low) for b in window)
            self._vars[var_name(nid, "upper")] = upper
            self._vars[var_name(nid, "middle")] = (upper + lower) / 2
            self._vars[var_name(nid, "lower")] = lower

        elif t == "highest-lowest":
            period = int(params.get("period", 14))
            sf = params.get("source_field", "high")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = bars[-period:]
            values = [float(getattr(b, sf, b.close)) for b in window]
            self._vars[var_name(nid, "highest")] = max(values)
            self._vars[var_name(nid, "lowest")] = min(values)

        elif t == "linear-regression":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
            n = period
            sx = n * (n - 1) / 2
            sx2 = n * (n - 1) * (2 * n - 1) / 6
            sy = sum(window)
            sxy = sum(i * window[i] for i in range(n))
            denom = n * sx2 - sx * sx
            slope_val = (n * sxy - sx * sy) / max(abs(denom), 1e-9)
            intercept = (sy - slope_val * sx) / n
            self._vars[var_name(nid, "value")] = intercept + slope_val * (n - 1)
            self._vars[var_name(nid, "slope")] = slope_val

        elif t == "standard-deviation":
            period = int(params.get("period", 20))
            sf = params.get("source_field", "close")
            if len(bars) < period:
                self._diag_manual_indicator_skips[nid] = self._diag_manual_indicator_skips.get(nid, 0) + 1
                return
            window = [float(getattr(b, sf, b.close)) for b in bars[-period:]]
            mean = sum(window) / period
            var = sum((x - mean) ** 2 for x in window) / period
            self._vars[var_name(nid, "std_dev")] = var ** 0.5

    def _pine_strategy_state(self) -> tuple[float, float]:
        """Return ``(signed_position_size, average_entry_price)`` for binding
        Pine ``strategy.position_size`` / ``strategy.position_avg_price`` in
        custom-node snippets.

        Pine convention: long → +qty, short → −qty, flat → 0. Avg price is 0
        when flat (Pine actually returns ``na`` there, but 0 keeps the common
        ``strategy.position_avg_price`` guards numerically well-defined and a
        flat book never reads it for a live position anyway).
        """
        meta = self._open_position_meta
        if self._open_position_id is not None and meta:
            qty = float(meta.get("quantity") or 0.0)
            avg = float(meta.get("entry_price") or 0.0)
            signed = qty if meta.get("direction") == "long" else -qty
            return signed, avg
        return 0.0, 0.0

    def _update_customs(self) -> None:
        """Dispatch each `pine-custom` node's interpreter for this bar.

        Sits between the indicator update (which writes `_vars`) and
        `_update_conditions` (which reads them). For each custom node:
          * gather upstream values from the IR's `input_vars` map into
            `bar_data` (plus the OHLCV scalars from the current bar so
            snippets like `out = close + 1` can resolve `close`)
          * call interp.eval(bar_data) — returns NA on internal failure
          * publish the result into `_vars` (scalar) or `_bool_vars`
            (boolean), keyed via the same `var_name(nid, out_name)`
            convention every other engine node uses, so downstream
            standard nodes wire to it as if it were a catalog indicator.

        Failure / per-bar stats are mirrored into `_custom_node_stats`
        so the backtest runner can surface them in result metrics for
        the audit panel.
        """
        if self._last_bar is None or not self._custom_interpreters:
            return
        from harness_core.engine.pine_interp.values import NA, is_na

        bar = self._last_bar
        ohlcv = {
            "open": float(bar.open),
            "high": float(bar.high),
            "low": float(bar.low),
            "close": float(bar.close),
            "volume": float(bar.volume),
        }
        ohlcv["hl2"] = (ohlcv["high"] + ohlcv["low"]) / 2.0
        ohlcv["hlc3"] = (ohlcv["high"] + ohlcv["low"] + ohlcv["close"]) / 3.0
        ohlcv["ohlc4"] = (ohlcv["open"] + ohlcv["high"] + ohlcv["low"] + ohlcv["close"]) / 4.0
        # Price-feed ohlcv handle names — wiring `c1.close` to `pf.ohlcv`
        # produces `input_vars["close"] = "<pf>__ohlcv"`, but the engine's
        # `_vars["<pf>__ohlcv"]` only ever carries the previous bar's
        # close (set in `_update_conditions` which runs AFTER this
        # method). So when a custom-node port named open/high/low/close/
        # volume is wired to a price-feed ohlcv output, we must unpack
        # the current bar's scalar field instead of reading the lagged
        # composite. Without this, snippets like `(high + low + close)/3`
        # see identical values for high/low/close on every bar after
        # the first. (Surfaced by the live Pine importer smoke test.)
        price_feed_ohlcv_vars: set[str] = {
            var_name(pf["id"], "ohlcv")
            for pf in self._ir_dict.get("price_feeds", []) or []
            if isinstance(pf, dict) and pf.get("id")
        }
        # Pine `strategy.*` runtime globals. The interpreter has no binding
        # for these — they reflect the engine's live position — so without
        # injecting them every `strategy.position_size`/`position_avg_price`
        # reference resolves to NA. A custom node that returns NA never
        # publishes its output, the downstream `compare` is then skipped
        # (it requires both operands present in `_vars`), its boolean stays
        # False, and any entry/exit gated on it can NEVER fire. That is the
        # exact failure mode behind imported strategies producing zero
        # trades: `strategy.position_size <= 0` becomes permanently false.
        pos_size, pos_avg = self._pine_strategy_state()
        strategy_state = {
            "strategy.position_size": pos_size,
            "strategy.position_avg_price": pos_avg,
        }
        timeframe = None
        try:
            feeds = self._ir_dict.get("price_feeds") or []
            if feeds:
                timeframe = (feeds[0].get("params") or {}).get("timeframe")
        except Exception:
            timeframe = None
        pine_bar_state = pine_bar_runtime_values(
            bar.ts_event,
            bar_index=max(0, self._diag_bars_total - 1),
            realtime=False,
            timeframe=timeframe,
        )
        for c in self._ir_dict.get("customs", []):
            cid = c.get("node_id") or c.get("id")
            interp = self._custom_interpreters.get(cid)
            if interp is None:
                continue
            # Gather inputs: each port name maps to either an upstream
            # variable in `_vars` / `_bool_vars`, or an OHLCV scalar
            # (`close`, `high`, ...) if no upstream is wired (the
            # snippet's free vars include the bar's open/high/low/close
            # implicitly). The interpreter pushes whatever we hand it
            # into its own history buffer so ta.sma(close, n) works.
            input_vars = c.get("input_vars") or {}
            signature = c.get("signature") or {}
            bar_data: dict[str, Any] = {}
            for port in signature.get("inputs", []):
                if not isinstance(port, dict):
                    continue
                name = port.get("name")
                if not isinstance(name, str):
                    continue
                upstream_var = input_vars.get(name)
                # OHLCV-port unpacking: when an OHLCV-named port is
                # wired straight to a price-feed `ohlcv` handle, hand
                # the interpreter the current bar's scalar field
                # rather than the lagged `<pf>__ohlcv` variable.
                # Mirrors how the existing indicator path reads
                # `bar.close` / `bar.high` directly.
                if name in ohlcv and upstream_var in price_feed_ohlcv_vars:
                    bar_data[name] = ohlcv[name]
                elif upstream_var and upstream_var in self._vars:
                    bar_data[name] = float(self._vars[upstream_var])
                elif upstream_var and upstream_var in self._bool_vars:
                    bar_data[name] = bool(self._bool_vars[upstream_var])
                elif name in ohlcv:
                    bar_data[name] = ohlcv[name]
                else:
                    # No upstream wire and no implicit OHLCV match.
                    # Hand NA — the interpreter's na-aware arithmetic
                    # will short-circuit any downstream computation.
                    bar_data[name] = NA
            # Always make the bar's OHLCV available for snippets that
            # reference them directly (matches Pine's implicit
            # `close`/`high`/`low`/`open`/`volume` globals).
            for k, v in ohlcv.items():
                bar_data.setdefault(k, v)
            # Bind Pine `strategy.*` position globals (see note above the
            # loop). setdefault so an explicit upstream wire — should one
            # ever exist — still wins.
            for name, value in strategy_state.items():
                bar_data.setdefault(name, value)
            for name, value in pine_bar_state.items():
                bar_data.setdefault(name, value)
            # Pine `input.*(...)` declarations are compiled into custom-node
            # params. Feed those values to the interpreter each bar so manual
            # custom nodes and sweep trials can use the current runtime value
            # without keeping `input.*` calls in the executable snippet.
            for name, raw in (c.get("params") or {}).items():
                if isinstance(name, str):
                    bar_data[name] = raw.get("value") if isinstance(raw, dict) and "value" in raw else raw

            try:
                result_value = interp.eval(bar_data=bar_data)
            except Exception as e:
                # Interpreter contract says eval() catches its own
                # errors and returns NA. This safety net catches a
                # bug INSIDE the interpreter itself (e.g. attribute
                # error in the lowering layer) so one broken custom
                # node doesn't kill the whole backtest run.
                stats = self._custom_node_stats.setdefault(cid, {
                    "bars_evaluated": 0, "failures": {}
                })
                stats["failures"][type(e).__name__] = (
                    stats["failures"].get(type(e).__name__, 0) + 1
                )
                continue

            stats = self._custom_node_stats.setdefault(cid, {
                "bars_evaluated": 0, "failures": {}
            })
            stats["bars_evaluated"] += 1
            # Mirror the interpreter's per-bar failure counter (set by
            # interpreter.eval when it caught an exception internally
            # and returned NA).
            if getattr(interp, "failure_count", None):
                stats["failures"] = dict(interp.failure_count)

            # Publish the first output (single-output v1) into the
            # variable bus. Boolean dataType lands in _bool_vars so
            # downstream gates and entry triggers can read it; any
            # other type lands in _vars as a float.
            outputs = signature.get("outputs") or []
            if not outputs or not isinstance(outputs[0], dict):
                continue
            out_name = outputs[0].get("name")
            out_dtype = outputs[0].get("dataType") or outputs[0].get("type") or "scalar"
            if not isinstance(out_name, str):
                continue
            published_key = var_name(cid, out_name)
            if is_na(result_value):
                # NA: do not overwrite previous bar's value — leave
                # downstream readers to see the prior bar (or absent
                # entry) rather than spurious zero.
                continue
            if out_dtype in {"boolean", "condition"}:
                self._bool_vars[published_key] = bool(result_value)
            else:
                try:
                    self._vars[published_key] = float(result_value)
                except (TypeError, ValueError):
                    # Unconvertible result (e.g. truthy NA stand-in
                    # from a broken snippet). Track it as a failure.
                    stats["failures"]["NonNumericOutput"] = (
                        stats["failures"].get("NonNumericOutput", 0) + 1
                    )

    def _update_conditions(self) -> None:
        if self._last_bar is None:
            return
        price = {
            "close": float(self._last_bar.close),
            "open": float(self._last_bar.open),
            "high": float(self._last_bar.high),
            "low": float(self._last_bar.low),
        }

        # Publish the master close into each feed's `<id>__ohlcv` slot.
        # In multi-feed mode `_apply_multi_feed_alignment` ran earlier
        # in on_bar and already wrote the per-feed last-closed close
        # into the same key — we must NOT overwrite that with the
        # master close for non-master feeds. Skip non-master feeds in
        # multi-feed mode.
        feeds = self._ir_dict.get("price_feeds", []) or []
        multi_feed_active = bool(self._aligned_feed_frames) and len(feeds) > 1
        master_id = self._master_feed_id
        for pf in feeds:
            pf_id = pf.get("id")
            if not pf_id:
                continue
            if multi_feed_active and pf_id != master_id:
                # Already published by `_apply_multi_feed_alignment`.
                continue
            self._vars[var_name(pf_id, "ohlcv")] = price["close"]

        for n in self._ir_dict.get("conditions", []):
            nid = n["id"]
            params = n.get("params", {})
            t = n["type"]

            if t == "threshold-cross":
                v_var = n["value_var"]
                if v_var is None or v_var not in self._vars:
                    continue
                val = self._vars[v_var]
                prev = self._prev_scalar_vars.get(v_var)
                level = float(params.get("level", 50))
                direction = params.get("direction", "crosses_above")
                if direction == "crosses_above":
                    result = prev is not None and val > level and prev <= level
                elif direction == "crosses_below":
                    result = prev is not None and val < level and prev >= level
                elif direction == "is_above":
                    result = val > level
                elif direction == "is_below":
                    result = val < level
                else:
                    result = False
                self._bool_vars[var_name(nid, "signal")] = bool(result)

            elif t == "crossover":
                f_var = n["fast_var"]
                s_var = n["slow_var"]
                if f_var is None or s_var is None or f_var not in self._vars or s_var not in self._vars:
                    continue
                f_cur = self._vars[f_var]
                s_cur = self._vars[s_var]
                f_prev = self._prev_scalar_vars.get(f_var)
                s_prev = self._prev_scalar_vars.get(s_var)
                ctype = params.get("type", "cross_above")
                if f_prev is None or s_prev is None:
                    result = False
                elif ctype == "cross_above":
                    result = f_cur > s_cur and f_prev <= s_prev
                else:
                    result = f_cur < s_cur and f_prev >= s_prev
                self._bool_vars[var_name(nid, "signal")] = bool(result)

            elif t == "compare":
                a_var = n.get("a_var")
                b_var = n.get("b_var")
                if not (a_var in self._vars and b_var in self._vars):
                    continue
                a, b = self._vars[a_var], self._vars[b_var]
                op = params.get("operator", ">")
                result = (
                    a > b if op == ">" else
                    a < b if op == "<" else
                    a >= b if op == ">=" else
                    a <= b if op == "<=" else
                    abs(a - b) < 1e-9
                )
                self._bool_vars[var_name(nid, "signal")] = bool(result)

            elif t == "range-check":
                v_var = n.get("value_var")
                if v_var not in self._vars:
                    continue
                val = self._vars[v_var]
                lo = float(params.get("min_value", 30))
                hi = float(params.get("max_value", 70))
                self._bool_vars[var_name(nid, "in_range")] = lo <= val <= hi
                self._bool_vars[var_name(nid, "out_of_range")] = val < lo or val > hi

            elif t == "time-filter":
                ts = self._last_bar.ts_event
                from datetime import datetime, timezone

                dt = datetime.fromtimestamp(ts / 1e9, tz=timezone.utc)
                hr = dt.hour
                hs = int(params.get("hour_start", 0))
                he = int(params.get("hour_end", 23))
                if hs <= he:
                    active = hs <= hr <= he
                else:
                    active = hr >= hs or hr <= he
                self._bool_vars[var_name(nid, "active")] = bool(active)

            elif t == "cooldown":
                trig_var = n.get("trigger_var")
                bars_left = self._cooldown_state.get(nid, 0)
                trig = self._bool_vars.get(trig_var, False) if trig_var else False
                if bars_left > 0:
                    self._bool_vars[var_name(nid, "filtered")] = False
                    self._cooldown_state[nid] = bars_left - 1
                else:
                    self._bool_vars[var_name(nid, "filtered")] = bool(trig)
                    if trig:
                        self._cooldown_state[nid] = int(params.get("bars", 5))

            elif t == "confirmation":
                trig_var = n.get("signal_var")
                trig = self._bool_vars.get(trig_var, False) if trig_var else False
                bars_required = int(params.get("bars", 3))
                history = self._confirmation_state.setdefault(nid, [])
                history.append(bool(trig))
                if len(history) > bars_required:
                    history.pop(0)
                self._bool_vars[var_name(nid, "confirmed")] = (
                    len(history) == bars_required and all(history)
                )

            elif t == "consecutive-bars":
                trig_var = n.get("trigger_var")
                trig = self._bool_vars.get(trig_var, False) if trig_var else False
                threshold = int(params.get("threshold", 3))
                state = self._cooldown_state.setdefault(nid, 0)
                if trig:
                    state += 1
                else:
                    state = 0
                self._cooldown_state[nid] = state
                self._vars[var_name(nid, "count")] = float(state)
                self._bool_vars[var_name(nid, "reached")] = state >= threshold

            elif t == "slope":
                v_var = n.get("value_var")
                if v_var not in self._vars:
                    continue
                bars_count = int(params.get("bars", 3))
                history = self._confirmation_state.setdefault(nid, [])
                history.append(float(self._vars[v_var]))
                if len(history) > bars_count + 1:
                    history[:] = history[-(bars_count + 1):]
                if len(history) >= 2:
                    rising = history[-1] > history[0]
                    falling = history[-1] < history[0]
                else:
                    rising = False
                    falling = False
                self._bool_vars[var_name(nid, "rising")] = rising
                self._bool_vars[var_name(nid, "falling")] = falling

    def _update_logic_gates(self) -> None:
        for n in self._ir_dict.get("logic_gates", []):
            nid = n["id"]
            inputs = n.get("inputs", {})
            t = n["type"]

            if t == "not-gate":
                v = inputs.get("signal")
                self._bool_vars[var_name(nid, "inverted")] = not self._bool_vars.get(v, False) if v else True
                continue

            vals = [self._bool_vars.get(v, False) for v in inputs.values() if v]
            if not vals:
                self._bool_vars[var_name(nid, "result")] = False
                continue
            if t == "and-gate":
                self._bool_vars[var_name(nid, "result")] = all(vals)
            elif t == "or-gate":
                self._bool_vars[var_name(nid, "result")] = any(vals)
            elif t == "majority":
                threshold = int(n.get("params", {}).get("threshold", 2))
                self._bool_vars[var_name(nid, "result")] = sum(vals) >= threshold

    def _manage_position(self, bar: Bar) -> None:
        if self.portfolio.is_flat(self.instrument_id):
            # PENDING-FILL GUARD (HFT V9 bug, forensic-data exposed):
            # When _check_entries submits an order at bar N close,
            # `_open_position_id` is set immediately. Nautilus
            # processes the fill at bar N+1, but in some event-order
            # configurations `_manage_position` runs BEFORE
            # `on_order_filled` on bar N+1 — at which point
            # `portfolio.is_flat()` still returns True (fill not yet
            # cached). Pre-fix, this branch would then wipe
            # `_entry_side`, `_stop_loss_price`, and `_take_profit_price`
            # to None. on_order_filled later checked `_entry_side is
            # not None` → False → SKIPPED its SL/TP recompute. Net
            # result: the position lived with SL=None and TP=None
            # for its entire lifetime, and the only exit pathway was
            # time-exit. (User-reported HFT V9 showed 163/163 time-exits
            # with `stop_loss_at_close: null` in every forensic log.)
            #
            # Fix: only wipe cached state when there is NO pending entry.
            # If `_open_position_id` is set, the order is either pending
            # or filled-but-not-cached-yet — preserve the SL/TP/side so
            # the next bar's check can fire normally.
            if self._open_position_id is None:
                self._entry_side = None
                self._stop_loss_price = None
                self._take_profit_price = None
                self._trail_hwm = None
                self._trail_lwm = None
                self._trail_active = False
                self._pine_orders_by_id.clear()
            else:
                # Counter so the audit can surface "pending-fill window
                # observed N times" — confirms the bug was real and
                # the guard is engaging.
                self._diag_pending_fill_state_preserved += 1
            return

        position = self._current_position()
        if position is None:
            return

        is_long = position.side == PositionSide.LONG
        high = float(bar.high)
        low = float(bar.low)
        close = float(bar.close)
        entry_px = float(position.avg_px_open) if position.avg_px_open else close
        direction = "long" if is_long else "short"

        native_exit_protected = bool(self._open_position_meta.get("native_exit_protected"))
        if not native_exit_protected:
            self._refresh_dynamic_risk_prices(direction)

        if self._open_position_id is not None:
            meta = self._open_position_meta
            if is_long:
                if high > meta["max_favorable_price"]:
                    meta["max_favorable_price"] = high
                if low < meta["max_adverse_price"]:
                    meta["max_adverse_price"] = low
                meta["mfe_pct"] = (meta["max_favorable_price"] / entry_px - 1) * 100
                meta["mae_pct"] = (meta["max_adverse_price"] / entry_px - 1) * 100
            else:
                if low < meta["max_favorable_price"]:
                    meta["max_favorable_price"] = low
                if high > meta["max_adverse_price"]:
                    meta["max_adverse_price"] = high
                meta["mfe_pct"] = (1 - meta["max_favorable_price"] / entry_px) * 100
                meta["mae_pct"] = (1 - meta["max_adverse_price"] / entry_px) * 100
            meta["bars_held"] += 1
            unrealized_pnl = (close - entry_px) * meta["quantity"] * (1 if is_long else -1)
            equity = self._equity_now() + unrealized_pnl
            self._mark_history.append({
                "position_id": self._open_position_id,
                "timestamp": self._bar_iso(bar),
                "close": close,
                "high": high,
                "low": low,
                "unrealized_pnl": round(unrealized_pnl, 4),
                "equity": round(equity, 4),
                "stop_loss": self._stop_loss_price,
                "take_profit": self._take_profit_price,
            })

        trail_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "trailing-stop"]
        if trail_cfgs and not native_exit_protected:
            params = trail_cfgs[0]["params"]
            if params.get("type") == "pine_ticks":
                trail_pct, activation_pct = self._pine_trailing_pct(trail_cfgs[0], direction, entry_px)
            else:
                trail_pct = float(params.get("trail_pct", 2)) / 100
                activation_pct = float(params.get("activation_pct", 1)) / 100
            if trail_pct > 0:
                if is_long:
                    self._trail_hwm = high if self._trail_hwm is None else max(self._trail_hwm, high)
                    if not self._trail_active and (self._trail_hwm / entry_px - 1) >= activation_pct:
                        self._trail_active = True
                        self._log_event("trailing_activated", bar, price=close,
                                        detail=f"HWM ${self._trail_hwm:.2f} → activation reached")
                    if self._trail_active:
                        candidate = self._trail_hwm * (1 - trail_pct)
                        if self._stop_loss_price is None or candidate > self._stop_loss_price:
                            old = self._stop_loss_price
                            self._stop_loss_price = candidate
                            self._log_event("trailing_stop_raised", bar, price=candidate,
                                            detail=f"SL ${old:.2f}→${candidate:.2f}" if old else f"SL set ${candidate:.2f}")
                else:
                    self._trail_lwm = low if self._trail_lwm is None else min(self._trail_lwm, low)
                    if not self._trail_active and (1 - self._trail_lwm / entry_px) >= activation_pct:
                        self._trail_active = True
                        self._log_event("trailing_activated", bar, price=close,
                                        detail=f"LWM ${self._trail_lwm:.2f} → activation reached")
                    if self._trail_active:
                        candidate = self._trail_lwm * (1 + trail_pct)
                        if self._stop_loss_price is None or candidate < self._stop_loss_price:
                            old = self._stop_loss_price
                            self._stop_loss_price = candidate
                            self._log_event("trailing_stop_lowered", bar, price=candidate,
                                            detail=f"SL ${old:.2f}→${candidate:.2f}" if old else f"SL set ${candidate:.2f}")

        # Stop-loss types: trailing_pct + trailing_atr ratchet the stop as price moves favorably.
        # Same LLM-lock pattern as the volatility-scaled TP block below:
        # if the decision-review node modified the SL at entry time,
        # the trailing-recompute must NOT widen the gap (it would
        # overwrite a tighter LLM-chosen stop with the formula stop).
        sl_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "stop-loss"]
        if (
            sl_cfgs
            and self._open_position_meta
            and not native_exit_protected
            and not self._open_position_meta.get("sl_locked_by_llm", False)
        ):
            sl_params = sl_cfgs[0]["params"]
            sl_type = sl_params.get("type", "fixed_pct")
            if sl_type in {"trailing_pct", "trailing_atr"}:
                activate_after = float(sl_params.get("activate_after_pct", 1.5)) / 100
                if sl_type == "trailing_pct":
                    trail_dist = float(sl_params.get("distance", 3)) / 100
                else:
                    atr_mult = float(sl_params.get("atr_multiplier", 2))
                    atr_vars = [k for k in self._vars if k.endswith("__atr")]
                    if atr_vars and self._vars[atr_vars[0]] > 0:
                        trail_dist = (atr_mult * self._vars[atr_vars[0]]) / max(close, 1e-9)
                    else:
                        trail_dist = 0.03  # safe default if ATR not yet warmed up
                if is_long:
                    hwm = self._open_position_meta["max_favorable_price"]
                    if (hwm / entry_px - 1) >= activate_after:
                        candidate = hwm * (1 - trail_dist)
                        if self._stop_loss_price is None or candidate > self._stop_loss_price:
                            self._stop_loss_price = candidate
                            self._log_event("trailing_stop_raised", bar, price=candidate,
                                            detail=f"trailing@{trail_dist*100:.2f}% → SL ${candidate:.2f}")
                else:
                    lwm = self._open_position_meta["max_favorable_price"]
                    if (1 - lwm / entry_px) >= activate_after:
                        candidate = lwm * (1 + trail_dist)
                        if self._stop_loss_price is None or candidate < self._stop_loss_price:
                            self._stop_loss_price = candidate
                            self._log_event("trailing_stop_lowered", bar, price=candidate,
                                            detail=f"trailing@{trail_dist*100:.2f}% → SL ${candidate:.2f}")

        # Volatility-scaled take-profit recomputes target each bar from current realised vol.
        tp_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "take-profit"]
        if (
            tp_cfgs
            and self._open_position_meta
            and not native_exit_protected
            # Respect LLM-modified TP: if the decision-review node
            # overrode the TP at entry time, the per-bar recompute
            # must NOT overwrite it — otherwise the LLM's input has
            # no effect on the actual exit price. The lock is cleared
            # naturally on the next entry (fresh meta dict).
            and not self._open_position_meta.get("tp_locked_by_llm", False)
        ):
            tp_params = tp_cfgs[0]["params"]
            if tp_params.get("type") == "volatility_scaled":
                vol_mult = float(tp_params.get("vol_multiplier", 1.5))
                vol_vars = [k for k in self._vars if k.endswith("__vol") or k.endswith("__atr")]
                if vol_vars and self._vars[vol_vars[0]] > 0:
                    vol_val = float(self._vars[vol_vars[0]])
                    # If ATR-like (price scale), use directly; if vol-like (fraction), use entry*vol.
                    if vol_val < 1.0:  # likely a vol fraction (annualised)
                        target_dist = vol_val * vol_mult * entry_px / max(self._bars_per_year() ** 0.5, 1)
                    else:
                        target_dist = vol_val * vol_mult
                    self._take_profit_price = entry_px + target_dist if is_long else entry_px - target_dist

        # Exit-priority order matches real-exchange semantics:
        # SL and TP are ACTIVE exchange orders that fire the moment
        # price touches the level — they fire INTRA-BAR. Time-exit is
        # a strategy-side timer that only fires at bar close.
        #
        # If both SL/TP would have fired AND bars_held has reached
        # max_bars on the same bar, the SL/TP wins because it would
        # have triggered earlier in the bar (intra-bar) before the
        # time-exit got a chance to look at bar close.
        #
        # Pre-fix this was the OTHER way around — time-exit was
        # checked first, masking every SL/TP that would have fired
        # on the same bar. The engine reported `exit_time_exit` for
        # positions whose exit_price was BEYOND the SL/TP level,
        # which is non-physical and inflated time-exit counts to
        # 100% of trades on strategies with tight stops + time
        # caps. (User-reported bug: HFT V9 showed 121/121 exits as
        # time-exit, including trades where exit price was above
        # the TP target.)
        if not native_exit_protected:
            if self._stop_loss_price is not None:
                if is_long and low <= self._stop_loss_price:
                    self._close_position("stop_loss", bar=bar, level=self._stop_loss_price)
                    return
                if not is_long and high >= self._stop_loss_price:
                    self._close_position("stop_loss", bar=bar, level=self._stop_loss_price)
                    return

            if self._take_profit_price is not None:
                if is_long and high >= self._take_profit_price:
                    self._close_position("take_profit", bar=bar, level=self._take_profit_price)
                    return
                if not is_long and low <= self._take_profit_price:
                    self._close_position("take_profit", bar=bar, level=self._take_profit_price)
                    return

        # Time-exit: force-close after N bars when SL/TP haven't fired.
        time_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "time-exit"]
        if time_cfgs and self._open_position_meta:
            max_bars = int(time_cfgs[0]["params"].get("max_bars", 24))
            if self._open_position_meta["bars_held"] >= max_bars:
                # FORENSIC INSTRUMENTATION (de3dd15+): if SL/TP WOULD
                # have crossed on this same bar but the SL/TP checks
                # above didn't fire, count the "ghost" cases so the
                # operator can see the bug without re-reading position
                # logs. A non-zero count here means either:
                #   - the SL/TP check is somehow being bypassed (state
                #     bug), or
                #   - the deploy hasn't picked up the priority-fix code
                # Symptom: every exit shows as time_exit even though
                # bar.high/low clearly crossed the configured levels.
                sl = self._stop_loss_price
                tp = self._take_profit_price
                if sl is not None:
                    if (is_long and low <= sl) or (not is_long and high >= sl):
                        self._diag_time_exit_but_sl_would_have_fired += 1
                if tp is not None:
                    if (is_long and high >= tp) or (not is_long and low <= tp):
                        self._diag_time_exit_but_tp_would_have_fired += 1
                self._close_position(
                    "time_exit", bar=bar,
                    # Pass the SL/TP state at close-time so we have a
                    # ground-truth record of whether they were set.
                    extra_diag={
                        "bar_high": high,
                        "bar_low": low,
                        "bar_close": close,
                        "stop_loss_at_close": sl,
                        "take_profit_at_close": tp,
                    },
                )
                return

        for sig in self._ir_dict.get("signals", []):
            if sig["action"] != "exit":
                continue
            if (sig.get("params") or {}).get("pine_command") in {
                "strategy.cancel",
                "strategy.cancel_all",
                "strategy.close_all",
            }:
                continue
            want_side = sig["direction"]
            if (want_side == "long" and is_long) or (want_side == "short" and not is_long):
                trig_var = sig.get("trigger_var")
                if trig_var and self._prev_signal_value(trig_var):
                    self._close_position("signal", bar=bar, signal_node=sig.get("id"))
                    return

        # Flip-position exit: while in a position, if the OPPOSITE flip
        # trigger fires, close NOW. _check_entries opens the reversed
        # position once the close fills and the book is flat — mirroring
        # the live runner's flip-exit (paper_runner.py:1273-1287).
        #
        # Without this, the backtest's flip-position handling lived ONLY in
        # _check_entries, which runs only when flat — so a flip strategy
        # (which is almost always in a position) would NEVER reverse on the
        # opposite signal. It rode each position to SL/TP/time-exit and only
        # then flipped, and every interim opposite-signal bar was silently
        # counted as `blocked_already_in_position`. Live, by contrast, flips
        # on every opposite-signal bar. That asymmetry made flip strategies
        # backtest as ~10x LESS active than they trade in deployment (the
        # HFT-runner discrepancy: 16-18 backtest trades vs 120-140 live).
        for sig in self._ir_dict.get("signals", []):
            if sig.get("action") != "entry" or sig.get("type") != "flip-position":
                continue
            long_trig = sig.get("long_trigger_var")
            short_trig = sig.get("short_trigger_var")
            if is_long and short_trig and self._prev_signal_value(short_trig):
                self._pending_flip_direction = "short"
                self._pending_flip_signal_id = sig.get("id")
                self._close_position("flip_signal", bar=bar, signal_node=sig.get("id"))
                return
            if (not is_long) and long_trig and self._prev_signal_value(long_trig):
                self._pending_flip_direction = "long"
                self._pending_flip_signal_id = sig.get("id")
                self._close_position("flip_signal", bar=bar, signal_node=sig.get("id"))
                return

        # Pine strategy.entry reversal: TradingView's strategy.entry() reverses
        # an open opposite-side position by default. Imported Pine may therefore
        # contain separate entry-long + entry-short nodes rather than the Kvants
        # flip-position node. Treat an opposite ordinary entry signal as a flip
        # close, then force the matching entry once Nautilus reports flat.
        for sig in self._ir_dict.get("signals", []):
            if sig.get("action") != "entry" or sig.get("type") not in {"entry-long", "entry-short"}:
                continue
            if (sig.get("params") or {}).get("pine_command") == "strategy.order":
                continue
            direction = sig.get("direction")
            if direction not in {"long", "short"}:
                continue
            if (is_long and direction != "short") or ((not is_long) and direction != "long"):
                continue
            trig_var = sig.get("trigger_var")
            if trig_var and self._prev_signal_value(trig_var):
                self._pending_flip_direction = direction
                self._pending_flip_signal_id = sig.get("id")
                self._close_position("flip_signal", bar=bar, signal_node=sig.get("id"))
                return

    def _current_position(self) -> Any:
        positions = self.cache.positions_open(instrument_id=self.instrument_id)
        return positions[0] if positions else None

    def _close_position(
        self,
        reason: str,
        *,
        bar: Bar | None = None,
        level: float | None = None,
        signal_node: str | None = None,
        extra_diag: dict[str, Any] | None = None,
    ) -> None:
        # DOUBLE-CLOSE GUARD: Nautilus's close_position() is async — the
        # close order is submitted now but the fill (and corresponding
        # cache update) lands on the NEXT bar. Between those two events
        # the strategy's _manage_position() still sees the position as
        # open via `_current_position()`, and the exit-signal branch
        # at the bottom of _manage_position could call _close_position
        # AGAIN. Two visible failure modes:
        #   1. Backtest: the second close_position() is a no-op at the
        #      venue (cache already reflects the close once the first
        #      fill lands) but it doubles _diag_exit_signal / time_exit,
        #      so the operator sees "121 exits" on a 60-trade strategy
        #      with no way to know it's a phantom count.
        #   2. Live: depending on the venue adapter, a second close
        #      could route as a new MARKET order against an
        #      already-flat-from-the-venue's-side position — turning
        #      a flat strategy into an unhedged short (or long).
        # Guard semantics: once _close_in_flight is True, every subsequent
        # call is counted as blocked and returns without action. Cleared
        # in on_order_filled when the close-side fill comes back.
        if self._close_in_flight:
            self._diag_close_in_flight_blocked += 1
            return
        position = self._current_position()
        if position is None:
            return
        self.cancel_all_orders(self.instrument_id)
        self._pine_orders_by_id.clear()
        self.close_position(position)
        self._close_in_flight = True
        self._close_in_flight_bars = 0

        # Track which exit pathway fired. Symmetry with the entry-side
        # counters — answers "do my exits fire the way the graph says?"
        # When trade_count is non-zero but the ratio of SL:TP:signal is
        # surprising, this surfaces it without forcing the operator to
        # walk the per-trade position_log.
        if reason == "stop_loss":
            self._diag_exit_stop_loss += 1
        elif reason == "take_profit":
            self._diag_exit_take_profit += 1
        elif reason == "signal":
            self._diag_exit_signal += 1
        elif reason == "time_exit":
            self._diag_exit_time_exit += 1
        elif reason == "flip_signal":
            self._diag_exit_flip += 1
        elif reason == "max_dd":
            # Already counted in _apply_max_dd_rules; recount here would
            # double-count. Leave the dedicated counter to the rule path.
            pass
        else:
            self._diag_exit_other += 1

        bar = bar or self._last_bar
        if bar is not None and self._open_position_id is not None:
            close_px = level if level is not None else float(bar.close)
            meta = self._open_position_meta
            entry_px = meta.get("entry_price", close_px)
            qty = meta.get("quantity", 0.0)
            sign = 1 if meta.get("direction") == "long" else -1
            est_pnl = (close_px - entry_px) * qty * sign
            detail = {
                "stop_loss": "intra-bar low/high crossed stop",
                "take_profit": "intra-bar high/low reached target",
                "signal": f"exit signal {signal_node} fired",
                "time_exit": "max bars held — forced exit",
                "max_dd": "max-drawdown-limit triggered close_all action",
            }.get(reason, reason)
            log_kwargs: dict[str, Any] = {
                "price": close_px,
                "detail": detail,
                "position_id": self._open_position_id,
                "estimated_pnl": round(est_pnl, 4),
            }
            # Forensic kwargs — emitted on the time-exit path so we
            # can see the bar's actual high/low + the SL/TP state
            # the engine had at close time. Lets the operator (or a
            # remote helper) verify whether SL/TP "should have"
            # fired before the time-exit kicked in.
            if extra_diag:
                log_kwargs.update(extra_diag)
            self._log_event(f"exit_{reason}", bar, **log_kwargs)
        # Snapshot before wiping so the subsequent close-fill log can
        # still reference the closed trade (see __init__ comment for
        # _last_closed_position_id).
        self._last_closed_position_id = self._open_position_id
        self._entry_side = None
        self._stop_loss_price = None
        self._take_profit_price = None
        self._open_position_id = None
        self._open_position_meta = {}

    def _apply_max_dd_rules(self, bar: Bar) -> None:
        """Enforce max-drawdown-limit nodes the LLM emitted into the graph.

        Previously these were tagged "risk" by the compiler but the
        engine never read them — the user thought they'd added a halt
        and they hadn't (finding 4 in the LLM-to-IR audit). Each bar:

          * track running peak equity
          * if (peak - current) / peak >= max_dd_pct → fire the action
          * action options (per catalog):
              halt_new_trades — block _check_entries until reset
              close_all       — close current position immediately
              reduce_50pct    — scale future sizing by 0.5

        The peak resets when equity climbs to a new HWM, so a recovered
        strategy can resume trading without manual reset.
        """
        max_dd_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "max-drawdown-limit"]
        if not max_dd_cfgs:
            return
        # MTM equity so an open-position drawdown triggers the rule
        # in real-time, not after the loss settles to cash. (Pre-fix:
        # a position underwater 30% wouldn't trip max_dd_pct=15 until
        # close — operator sees -30% on the chart but the engine
        # behaves as if drawdown is 0.)
        equity = self._equity_with_mtm()
        if equity <= 0:
            return
        if self._peak_equity <= 0:
            self._peak_equity = equity
        elif equity > self._peak_equity:
            self._peak_equity = equity
            # Climbing to a new HWM clears prior soft-caps — the strategy
            # has recovered. Both the halt flag AND the size reduction
            # reset, so the next trade goes in at full size with no halt.
            # If the user wanted permanent halt they should have used the
            # close_all action which sells out as well, not the
            # halt_new_trades action which is a soft cap.
            if self._halted_by_max_dd or self._reduce_size_mult < 1.0:
                self._halted_by_max_dd = False
                self._reduce_size_mult = 1.0
                self._log_event(
                    "max_dd_cleared",
                    bar,
                    detail=f"equity recovered to new HWM ${equity:.2f} — halt + size-reduction cleared",
                )

        for cfg in max_dd_cfgs:
            params = cfg.get("params") or {}
            max_dd_pct = float(params.get("max_dd_pct", 10))
            action = params.get("action", "halt_new_trades")
            dd_pct = (self._peak_equity - equity) / self._peak_equity * 100.0
            if dd_pct < max_dd_pct:
                continue
            if action == "halt_new_trades" and not self._halted_by_max_dd:
                self._halted_by_max_dd = True
                self._log_event(
                    "max_dd_halt",
                    bar,
                    detail=f"DD {dd_pct:.2f}% ≥ {max_dd_pct:.2f}% — blocking new entries",
                )
            elif action == "close_all":
                if not self.portfolio.is_flat(self.instrument_id):
                    self._diag_exit_max_dd += 1
                    self._close_position("max_dd", bar=bar)
                if not self._halted_by_max_dd:
                    self._halted_by_max_dd = True
                    self._log_event(
                        "max_dd_close_all",
                        bar,
                        detail=f"DD {dd_pct:.2f}% ≥ {max_dd_pct:.2f}% — closed all + halted",
                    )
            elif action == "reduce_50pct":
                if self._reduce_size_mult > 0.5:
                    self._reduce_size_mult = 0.5
                    self._log_event(
                        "max_dd_reduce",
                        bar,
                        detail=f"DD {dd_pct:.2f}% ≥ {max_dd_pct:.2f}% — sizing × 0.5",
                    )
            return  # First triggering rule wins — don't double-apply

    def _check_entries(self, bar: Bar) -> None:
        self._diag_bars_seen += 1
        # max-drawdown-limit halt — block BEFORE evaluating signals so
        # halted bars don't inflate the "fired but blocked" diagnostic
        # numbers. The dedicated _diag_blocked_max_dd counts how many
        # times entry evaluation was skipped. (finding 4)
        if self._halted_by_max_dd:
            self._diag_blocked_max_dd += 1
            return
        for sig in self._ir_dict.get("signals", []):
            if sig["action"] != "entry":
                continue

            sig_id = sig.get("id") or sig.get("type") or "?"
            if (
                self._pending_flip_direction is not None
                and self._pending_flip_signal_id not in {None, sig_id}
            ):
                continue

            if sig["type"] == "flip-position":
                long_trig = sig.get("long_trigger_var")
                short_trig = sig.get("short_trigger_var")
                fire_long = self._prev_signal_value(long_trig) if long_trig else False
                fire_short = self._prev_signal_value(short_trig) if short_trig else False
                # Honor a pending reversal recorded when a flip-close fired on
                # an earlier bar. The triggering signal (e.g. a one-bar
                # crossover) may no longer be set now that the close has
                # filled and the book is flat, so the recorded direction
                # forces the reverse entry that live executes same-bar.
                pending_for_this = (
                    self._pending_flip_direction is not None
                    and self._pending_flip_signal_id in {None, sig_id}
                )
                if pending_for_this and self._pending_flip_direction == "long":
                    fire_long, fire_short = True, False
                elif pending_for_this and self._pending_flip_direction == "short":
                    fire_long, fire_short = False, True
                if fire_long and not fire_short:
                    direction = "long"
                elif fire_short and not fire_long:
                    direction = "short"
                else:
                    if pending_for_this:
                        self._pending_flip_direction = None
                        self._pending_flip_signal_id = None
                    continue
                if pending_for_this:
                    self._pending_flip_direction = None
                    self._pending_flip_signal_id = None
                self._diag_signal_fired[sig_id] = self._diag_signal_fired.get(sig_id, 0) + 1
            else:
                trig_var = sig.get("trigger_var")
                pending_for_this = (
                    self._pending_flip_direction == sig.get("direction")
                    and self._pending_flip_signal_id in {None, sig_id}
                )
                if not pending_for_this and not trig_var:
                    continue
                if not pending_for_this:
                    if not self._prev_signal_value(trig_var):
                        continue
                else:
                    self._pending_flip_direction = None
                    self._pending_flip_signal_id = None
                self._diag_signal_fired[sig_id] = self._diag_signal_fired.get(sig_id, 0) + 1
                direction = sig["direction"]

            # From here on the signal DID fire — every subsequent `continue`
            # is a real "could have traded but didn't", so we tag the
            # specific reason for the user.
            if self._open_position_id is not None:
                self._diag_blocked_already_in_position += 1
                continue
            self._diag_entry_attempts += 1

            order_side = OrderSide.BUY if direction == "long" else OrderSide.SELL
            qty, leverage, qty_zero_reason = self._compute_size(direction, bar)
            pine_qty = self._signal_scalar(sig, "qty")
            if pine_qty is not None:
                qty = pine_qty
            if qty <= 0:
                self._diag_blocked_qty_zero += 1
                if qty_zero_reason:
                    self._diag_blocked_qty_zero_reasons[qty_zero_reason] = (
                        self._diag_blocked_qty_zero_reasons.get(qty_zero_reason, 0) + 1
                    )
                continue

            instrument = self.cache.instrument(self.instrument_id)
            if instrument is None:
                self._diag_blocked_instrument_missing += 1
                continue
            order_kind, limit_price, stop_price = self._pine_entry_order_fields(sig)
            if order_kind is None:
                self._diag_blocked_qty_zero += 1
                self._diag_blocked_qty_zero_reasons["pine_order_price_missing"] = (
                    self._diag_blocked_qty_zero_reasons.get("pine_order_price_missing", 0) + 1
                )
                continue

            # Compute SL/TP BEFORE quantization + LLM review so the
            # reviewer sees the same fully-configured order the engine
            # would submit. Quantization comes after any LLM-driven qty
            # modification so the final on-the-wire quantity is what
            # actually gets routed to Nautilus.
            entry_price = float(bar.close)
            proposed_stop = self._compute_stop(direction, entry_price)
            proposed_tp = self._compute_tp(direction, entry_price, proposed_stop)

            # LLM decision review (if the llm-decision-review node is
            # in the graph + enabled for this mode). Approves / blocks
            # / modifies the proposed (qty, stop, tp) before the order
            # gets quantized and submitted.
            review_result = self._llm_decision_review(
                sig=sig,
                direction=direction,
                entry_price=entry_price,
                qty=qty,
                leverage=leverage,
                stop=proposed_stop,
                tp=proposed_tp,
                bar=bar,
            )
            llm_modified_tp = False
            llm_modified_sl = False
            if review_result is not None:
                if review_result.blocked:
                    # Counted inside _llm_decision_review; skip the
                    # submission and move on.
                    continue
                if review_result.new_qty is not None:
                    qty = review_result.new_qty
                if review_result.new_stop is not None:
                    proposed_stop = review_result.new_stop
                    llm_modified_sl = True
                if review_result.new_tp is not None:
                    proposed_tp = review_result.new_tp
                    llm_modified_tp = True

            quantity = instrument.make_qty(qty)
            if quantity.as_decimal() <= 0:
                self._diag_blocked_quantity_decimal_zero += 1
                continue

            self._diag_entries_submitted += 1
            order = self._make_entry_order(
                instrument,
                order_side,
                quantity,
                order_kind,
                limit_price=limit_price,
                stop_price=stop_price,
            )
            order_id = str((sig.get("params") or {}).get("id") or sig_id)
            native_bracket = None
            if not self._has_native_trailing_exit():
                native_bracket = self._make_native_bracket_order_list(
                    instrument,
                    order_side,
                    quantity,
                    order_kind,
                    limit_price=limit_price,
                    stop_price=stop_price,
                    sl_price=proposed_stop,
                    tp_price=proposed_tp,
                )
            submit_obj = native_bracket or order
            native_exit_post_fill = (
                native_bracket is None
                and (
                    proposed_stop is not None
                    or proposed_tp is not None
                    or self._has_native_trailing_exit()
                )
            )
            self._entry_side = order_side
            # Lock in the (possibly LLM-modified) SL/TP for the engine's
            # intra-bar checks.
            self._stop_loss_price = proposed_stop
            self._take_profit_price = proposed_tp

            self._position_seq += 1
            self._open_position_id = self._position_seq
            self._open_position_meta = {
                "position_id": self._position_seq,
                "direction": direction,
                "leverage": leverage,
                "quantity": qty,
                "entry_price": entry_price,
                "entry_time": self._bar_iso(bar),
                "max_favorable_price": entry_price,
                "max_adverse_price": entry_price,
                "mfe_pct": 0.0,
                "mae_pct": 0.0,
                "bars_held": 0,
                "stop_loss": self._stop_loss_price,
                "take_profit": self._take_profit_price,
                "native_exit_protected": native_bracket is not None,
                "native_exit_post_fill": native_exit_post_fill,
                "pine_order_id": order_id,
                "pine_order_kind": order_kind,
                "entry_signal_node": sig.get("id"),
                "entry_signal_type": sig["type"],
                # Lock flags: when the LLM-decision-review modified SL/TP
                # we record it here so the per-bar volatility-scaled-TP
                # and trailing-SL recomputes in _manage_position know
                # NOT to overwrite the LLM's choice. Without these flags
                # the LLM would propose a tighter TP, the per-bar
                # `volatility_scaled` recompute would replace it on
                # bar 1 with the formula-derived TP, and the LLM's input
                # effectively does nothing.
                "tp_locked_by_llm": llm_modified_tp,
                "sl_locked_by_llm": llm_modified_sl,
            }
            self._log_event(
                "entry_signal",
                bar,
                price=entry_price,
                position_id=self._position_seq,
                detail=f"{direction.upper()} signal from node {sig.get('id')}",
                quantity=qty,
                leverage=leverage,
            )
            self._log_event(
                "order_submitted",
                bar,
                price=entry_price,
                position_id=self._position_seq,
                detail=self._order_detail(order_kind, order_side, qty, limit_price, stop_price),
                quantity=qty,
            )
            if self._stop_loss_price is not None:
                self._log_event(
                    "stop_loss_set",
                    bar,
                    price=self._stop_loss_price,
                    position_id=self._position_seq,
                    detail=f"SL @ ${self._stop_loss_price:.2f}",
                )
            if self._take_profit_price is not None:
                self._log_event(
                    "take_profit_set",
                    bar,
                    price=self._take_profit_price,
                    position_id=self._position_seq,
                    detail=f"TP @ ${self._take_profit_price:.2f}",
                )
            if native_bracket is not None:
                self.submit_order_list(native_bracket)
            else:
                self.submit_order(order)
            self._remember_pine_order(order_id, submit_obj)
            return

    def _prev_signal_value(self, var: str | None) -> bool:
        if not var:
            return True
        if var in self._prev_bool_vars:
            return bool(self._prev_bool_vars[var])
        if var in self._prev_scalar_vars:
            return bool(self._prev_scalar_vars[var])
        if var in self._bool_vars:
            return bool(self._bool_vars[var])
        return bool(self._vars.get(var, 0.0))

    def _signal_fired(self, sig: dict[str, Any]) -> bool:
        return self._prev_signal_value(sig.get("trigger_var"))

    def _signal_scalar(self, sig: dict[str, Any], handle: str) -> float | None:
        return self._var_scalar(sig.get(f"{handle}_var"))

    def _var_scalar(self, var: str | None) -> float | None:
        if not var:
            return None
        raw = self._vars.get(var)
        if raw is None:
            raw = self._prev_scalar_vars.get(var)
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        return value

    def _pine_entry_order_fields(self, sig: dict[str, Any]) -> tuple[str | None, float | None, float | None]:
        params = sig.get("params") or {}
        requested = str(params.get("pine_order_type") or "market")
        limit_price = self._signal_scalar(sig, "limit_price")
        stop_price = self._signal_scalar(sig, "stop_price")
        if requested == "limit" and limit_price is None:
            return None, None, None
        if requested == "stop_market" and stop_price is None:
            return None, None, None
        if requested == "stop_limit" and (limit_price is None or stop_price is None):
            return None, None, None
        if limit_price is not None and stop_price is not None:
            return "stop_limit", limit_price, stop_price
        if limit_price is not None:
            return "limit", limit_price, None
        if stop_price is not None:
            return "stop_market", None, stop_price
        return "market", None, None

    def _make_entry_order(
        self,
        instrument: Any,
        order_side: OrderSide,
        quantity: Quantity,
        order_kind: str,
        *,
        limit_price: float | None,
        stop_price: float | None,
        reduce_only: bool = False,
        tags: list[str] | None = None,
    ) -> Any:
        common = {
            "instrument_id": self.instrument_id,
            "order_side": order_side,
            "quantity": quantity,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": reduce_only,
            "tags": tags,
        }
        if order_kind == "limit":
            return self.order_factory.limit(
                **common,
                price=instrument.make_price(limit_price),
            )
        if order_kind == "stop_market":
            return self.order_factory.stop_market(
                **common,
                trigger_price=instrument.make_price(stop_price),
            )
        if order_kind == "stop_limit":
            return self.order_factory.stop_limit(
                **common,
                price=instrument.make_price(limit_price),
                trigger_price=instrument.make_price(stop_price),
            )
        return self.order_factory.market(**common)

    def _make_native_bracket_order_list(
        self,
        instrument: Any,
        order_side: OrderSide,
        quantity: Quantity,
        order_kind: str,
        *,
        limit_price: float | None,
        stop_price: float | None,
        sl_price: float | None,
        tp_price: float | None,
    ) -> Any | None:
        if sl_price is None or tp_price is None:
            return None
        if order_kind == "stop_market":
            return None
        entry_order_type = {
            "market": OrderType.MARKET,
            "limit": OrderType.LIMIT,
            "stop_limit": OrderType.STOP_LIMIT,
        }.get(order_kind)
        if entry_order_type is None:
            return None
        kwargs: dict[str, Any] = {
            "instrument_id": self.instrument_id,
            "order_side": order_side,
            "quantity": quantity,
            "entry_order_type": entry_order_type,
            "sl_trigger_price": instrument.make_price(sl_price),
            "tp_price": instrument.make_price(tp_price),
            "time_in_force": TimeInForce.GTC,
            "sl_time_in_force": TimeInForce.GTC,
            "tp_time_in_force": TimeInForce.GTC,
            "entry_tags": ["ENTRY", "PINE_ENTRY"],
            "sl_tags": ["STOP_LOSS", "PINE_EXIT"],
            "tp_tags": ["TAKE_PROFIT", "PINE_EXIT"],
        }
        if order_kind in {"limit", "stop_limit"}:
            kwargs["entry_price"] = instrument.make_price(limit_price)
        if order_kind == "stop_limit":
            kwargs["entry_trigger_price"] = instrument.make_price(stop_price)
        try:
            return self.order_factory.bracket(**kwargs)
        except Exception as exc:  # noqa: BLE001 - fall back to post-fill exit objects
            if self._last_bar is not None:
                self._log_event(
                    "native_bracket_fallback",
                    self._last_bar,
                    detail=f"Nautilus bracket creation failed: {type(exc).__name__}: {exc}",
                )
            return None

    def _orders_from_object(self, order_obj: Any) -> list[Any]:
        orders = getattr(order_obj, "orders", None)
        if orders is not None:
            return list(orders)
        if isinstance(order_obj, (list, tuple)):
            return list(order_obj)
        return [order_obj]

    def _remember_pine_order(self, order_id: str | None, order_obj: Any) -> None:
        if not order_id:
            return
        self._pine_orders_by_id[order_id] = self._orders_from_object(order_obj)

    def _order_detail(
        self,
        order_kind: str,
        order_side: OrderSide,
        qty: float,
        limit_price: float | None,
        stop_price: float | None,
    ) -> str:
        bits = [order_kind, order_side.name, f"qty={qty:.6f}"]
        if limit_price is not None:
            bits.append(f"limit={limit_price:.8f}")
        if stop_price is not None:
            bits.append(f"stop={stop_price:.8f}")
        return " ".join(bits)

    def _process_pine_order_actions(self, bar: Bar) -> None:
        for sig in self._ir_dict.get("signals", []):
            params = sig.get("params") or {}
            command = params.get("pine_command")
            if command not in {"strategy.cancel", "strategy.cancel_all", "strategy.close_all"}:
                continue
            if not self._signal_fired(sig):
                continue
            if command == "strategy.cancel_all":
                self.cancel_all_orders(self.instrument_id)
                self._pine_orders_by_id.clear()
                self._log_event("pine_cancel_all", bar, detail="strategy.cancel_all cancelled pending orders")
            elif command == "strategy.cancel":
                order_id = str(params.get("id") or "")
                cancelled = 0
                for order in self._pine_orders_by_id.pop(order_id, []):
                    self.cancel_order(order)
                    cancelled += 1
                self._log_event(
                    "pine_cancel",
                    bar,
                    detail=f"strategy.cancel({order_id!r}) cancelled {cancelled} pending order(s)",
                )
            elif command == "strategy.close_all" and not self._close_in_flight:
                if self.portfolio.is_flat(self.instrument_id):
                    continue
                self.cancel_all_orders(self.instrument_id)
                self.close_all_positions(self.instrument_id)
                self._pine_orders_by_id.clear()
                self._close_in_flight = True
                self._close_in_flight_bars = 0
                self._diag_exit_signal += 1
                self._log_event("pine_close_all", bar, detail="strategy.close_all submitted close_all_positions")
                self._last_closed_position_id = self._open_position_id
                self._entry_side = None
                self._stop_loss_price = None
                self._take_profit_price = None
                self._open_position_id = None
                self._open_position_meta = {}
                return

    def _has_native_trailing_exit(self) -> bool:
        cfg = next((r for r in self._ir_dict.get("risk", []) if r["type"] == "trailing-stop"), None)
        if not cfg:
            return False
        return (cfg.get("params") or {}).get("type") == "pine_ticks" and self._trailing_offset_price(cfg) is not None

    def _submit_post_fill_exit_orders(self, bar: Bar, fill_price: float, fill_qty: float) -> None:
        meta = self._open_position_meta
        if not meta.get("native_exit_post_fill") or meta.get("native_exit_protected"):
            return
        instrument = self.cache.instrument(self.instrument_id)
        if instrument is None:
            return
        direction = meta.get("direction")
        if direction not in {"long", "short"}:
            return
        exit_side = OrderSide.SELL if direction == "long" else OrderSide.BUY
        qty = fill_qty if fill_qty > 0 else float(meta.get("quantity") or 0.0)
        if qty <= 0:
            return
        quantity = instrument.make_qty(qty)
        submitted: list[Any] = []
        if self._stop_loss_price is not None:
            order = self.order_factory.stop_market(
                instrument_id=self.instrument_id,
                order_side=exit_side,
                quantity=quantity,
                trigger_price=instrument.make_price(self._stop_loss_price),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
                tags=["STOP_LOSS", "PINE_EXIT"],
            )
            self.submit_order(order)
            submitted.append(order)
        if self._take_profit_price is not None:
            order = self.order_factory.limit(
                instrument_id=self.instrument_id,
                order_side=exit_side,
                quantity=quantity,
                price=instrument.make_price(self._take_profit_price),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
                tags=["TAKE_PROFIT", "PINE_EXIT"],
            )
            self.submit_order(order)
            submitted.append(order)
        trailing_order = self._make_trailing_exit_order(instrument, exit_side, quantity, fill_price)
        if trailing_order is not None:
            self.submit_order(trailing_order)
            submitted.append(trailing_order)
        if not submitted:
            return
        meta["native_exit_protected"] = True
        meta["native_exit_post_fill"] = False
        order_id = str(meta.get("pine_order_id") or "")
        if order_id:
            self._pine_orders_by_id.setdefault(order_id, []).extend(submitted)
        self._log_event(
            "native_exit_orders_submitted",
            bar,
            position_id=self._open_position_id,
            price=fill_price,
            detail=f"submitted {len(submitted)} Nautilus reduce-only exit order(s)",
            quantity=qty,
        )

    def _make_trailing_exit_order(
        self,
        instrument: Any,
        exit_side: OrderSide,
        quantity: Quantity,
        entry_price: float,
    ) -> Any | None:
        cfg = next((r for r in self._ir_dict.get("risk", []) if r["type"] == "trailing-stop"), None)
        if not cfg or (cfg.get("params") or {}).get("type") != "pine_ticks":
            return None
        offset_price = self._trailing_offset_price(cfg)
        if offset_price is None or offset_price <= 0:
            return None
        direction = "long" if exit_side == OrderSide.SELL else "short"
        activation_price = self._trailing_activation_price(cfg, direction, entry_price)
        kwargs: dict[str, Any] = {
            "instrument_id": self.instrument_id,
            "order_side": exit_side,
            "quantity": quantity,
            "trailing_offset": Decimal(str(offset_price)),
            "trailing_offset_type": TrailingOffsetType.PRICE,
            "time_in_force": TimeInForce.GTC,
            "reduce_only": True,
            "tags": ["TRAILING_STOP", "PINE_EXIT"],
        }
        if activation_price is not None:
            kwargs["trigger_price"] = instrument.make_price(activation_price)
        return self.order_factory.trailing_stop_market(**kwargs)

    def _finalize_native_exit_fill(self, event: Any, bar: Bar, fill_price: float, fill_qty: float) -> None:
        reason = self._native_exit_reason(event)
        if reason == "stop_loss":
            self._diag_exit_stop_loss += 1
        elif reason == "take_profit":
            self._diag_exit_take_profit += 1
        elif reason == "trailing_stop":
            self._diag_exit_other += 1
        else:
            self._diag_exit_signal += 1
        meta = self._open_position_meta
        entry_px = float(meta.get("entry_price") or fill_price)
        qty = float(meta.get("quantity") or fill_qty or 0.0)
        sign = 1 if meta.get("direction") == "long" else -1
        est_pnl = (fill_price - entry_px) * qty * sign
        self._log_event(
            f"exit_{reason}",
            bar,
            price=fill_price,
            position_id=self._open_position_id,
            estimated_pnl=round(est_pnl, 4),
            quantity=fill_qty,
            detail="Nautilus native exit order filled",
        )
        self.cancel_all_orders(self.instrument_id)
        self._pine_orders_by_id.clear()
        self._last_closed_position_id = self._open_position_id
        self._entry_side = None
        self._stop_loss_price = None
        self._take_profit_price = None
        self._open_position_id = None
        self._open_position_meta = {}
        self._trail_hwm = None
        self._trail_lwm = None
        self._trail_active = False

    def _native_exit_reason(self, event: Any) -> str:
        tags: set[str] = set()
        client_order_id = getattr(event, "client_order_id", None)
        if client_order_id is not None:
            try:
                order = self.cache.order(client_order_id)
                tags = {str(tag) for tag in (getattr(order, "tags", None) or [])}
            except Exception:
                tags = set()
        if "STOP_LOSS" in tags:
            return "stop_loss"
        if "TAKE_PROFIT" in tags:
            return "take_profit"
        if "TRAILING_STOP" in tags:
            return "trailing_stop"
        return "native_order"

    def _price_tick_size(self) -> float | None:
        instrument = self.cache.instrument(self.instrument_id)
        if instrument is None:
            return None
        increment = getattr(instrument, "price_increment", None)
        try:
            return float(increment.as_decimal())
        except Exception:
            try:
                return float(increment)
            except (TypeError, ValueError):
                return None

    def _risk_tick_price(
        self,
        cfg: dict[str, Any],
        direction: str,
        *,
        kind: str,
        entry_price: float,
    ) -> float | None:
        if entry_price <= 0:
            return None
        suffix = "loss_ticks" if kind == "loss" else "profit_ticks"
        tick_size = self._price_tick_size()
        if tick_size is None or tick_size <= 0:
            return None
        for key in (f"{direction}_{suffix}_var", f"{suffix}_var"):
            ticks = self._var_scalar(cfg.get(key))
            if ticks is None:
                continue
            distance = ticks * tick_size
            if kind == "loss":
                return entry_price - distance if direction == "long" else entry_price + distance
            return entry_price + distance if direction == "long" else entry_price - distance
        return None

    def _trailing_offset_price(self, cfg: dict[str, Any]) -> float | None:
        ticks = self._var_scalar(cfg.get("trail_offset_var"))
        if ticks is None:
            return None
        tick_size = self._price_tick_size()
        if tick_size is None or tick_size <= 0:
            return None
        return ticks * tick_size

    def _trailing_activation_price(
        self,
        cfg: dict[str, Any],
        direction: str,
        entry_price: float,
    ) -> float | None:
        ticks = self._var_scalar(cfg.get("trail_points_var"))
        if ticks is None:
            return None
        tick_size = self._price_tick_size()
        if tick_size is None or tick_size <= 0:
            return None
        offset = ticks * tick_size
        return entry_price + offset if direction == "long" else entry_price - offset

    def _pine_trailing_pct(self, cfg: dict[str, Any], direction: str, entry_price: float) -> tuple[float, float]:
        if entry_price <= 0:
            return 0.0, 0.0
        offset_price = self._trailing_offset_price(cfg)
        if offset_price is None:
            return 0.0, 0.0
        activation_price = self._trailing_activation_price(cfg, direction, entry_price)
        activation_pct = 0.0
        if activation_price is not None:
            activation_pct = abs(activation_price - entry_price) / entry_price
        return offset_price / entry_price, activation_pct

    def _llm_decision_review(
        self,
        *,
        sig: dict[str, Any],
        direction: str,
        entry_price: float,
        qty: float,
        leverage: int,
        stop: float | None,
        tp: float | None,
        bar: Bar,
    ) -> Any:
        """Call the LLM sanity-check node, if present + enabled.

        Returns a small adapter object with attributes `.blocked`,
        `.new_qty`, `.new_stop`, `.new_tp` so the caller can branch
        without depending on the bridge module's exact shape. Returns
        None when no review node is present OR review is disabled for
        the current mode (e.g. backtest with run_in_backtest=off).

        All counter bookkeeping happens inside — caller only acts on
        the return value.
        """
        # Locate the llm-decision-review config from the compiled IR.
        review_cfgs = [
            r for r in self._ir_dict.get("risk", [])
            if r.get("type") == "llm-decision-review"
        ]
        if not review_cfgs:
            return None  # no node, normal flow

        # The LLM decision-review bridge (product ``app.ai.decision_review``)
        # is not included in the standalone harness — log the skip and let
        # the entry proceed unreviewed, the same degradation path the
        # product engine takes when the bridge import fails.
        self._log_event(
            "llm_review_skipped", bar,
            detail="llm-decision-review bridge not available in the standalone harness",
        )
        return None

    def _compute_size(self, direction: str, bar: Bar) -> tuple[float, int, str | None]:
        """Compute (qty, leverage, qty_zero_reason).

        `qty_zero_reason` is None when qty > 0. When qty is 0 the string
        names the specific gate that returned 0 so the operator can tell
        whether to fix sizing config, indicator wiring, or capital.
        Values: "no_sizing_node", "no_account", "no_equity", "no_price",
        "atr_var_missing", "atr_zero", "vol_var_missing", "vol_zero",
        "unknown_sizing_type". A single bucket ("qty_zero") would
        collapse five distinct user fixes into one — see finding 5 in
        the execution-fidelity audit.
        """
        sizings = self._ir_dict.get("sizing", [])
        if not sizings:
            return 0.0, 1, "no_sizing_node"
        sizing = sizings[0]
        params = sizing["params"]
        leverage = int(params.get("leverage", 1))

        account = self.portfolio.account(self.instrument_id.venue)
        if account is None:
            return 0.0, leverage, "no_account"
        equity = float(account.balance_total().as_decimal()) if account.balance_total() else 0.0
        if equity <= 0:
            return 0.0, leverage, "no_equity"

        price = float(bar.close)
        if price <= 0:
            return 0.0, leverage, "no_price"

        # Conviction multiplier: when a signal-strength input is wired,
        # scale notional by min_size_factor + (1 - min_size_factor) × strength.
        # min_size_factor=0.5 means weak signals trade at 50%, strong at 100%.
        # Pure full-size: leave the strength wire disconnected.
        strength_var = sizing.get("strength_var")
        min_factor = float(params.get("min_size_factor", 1.0)) if strength_var else 1.0
        if strength_var and strength_var in self._vars:
            strength = max(0.0, min(1.0, float(self._vars[strength_var])))
            conviction_mult = min_factor + (1.0 - min_factor) * strength
        else:
            conviction_mult = 1.0

        if sizing["type"] == "fixed-percentage":
            size_pct = float(params.get("size_pct", 2))
            notional = equity * (size_pct / 100) * leverage * conviction_mult
            notional = self._apply_exposure_cap(notional, equity, leverage)
            return notional / price * self._reduce_size_mult, leverage, None

        if sizing["type"] == "atr-based-sizing":
            risk_pct = float(params.get("risk_pct", 1.5))
            atr_mult = float(params.get("atr_multiplier", 2.0))
            atr_var = sizing.get("atr_var")
            if not atr_var or atr_var not in self._vars:
                return 0.0, leverage, "atr_var_missing"
            atr_val = self._vars[atr_var]
            if atr_val <= 0:
                return 0.0, leverage, "atr_zero"
            risk_budget = equity * (risk_pct / 100)
            stop_dist_pct = (atr_val * atr_mult) / price
            total_loss_pct = stop_dist_pct + 0.002
            notional = min(risk_budget / total_loss_pct, equity * leverage)
            notional = self._apply_exposure_cap(notional, equity, leverage)
            return notional / price * self._reduce_size_mult, leverage, None

        if sizing["type"] == "volatility-target":
            target_vol = float(params.get("target_vol", 20)) / 100
            vol_var = sizing.get("volatility_var")
            if not vol_var or vol_var not in self._vars:
                return 0.0, leverage, "vol_var_missing"
            realised_vol = self._vars[vol_var]
            if realised_vol <= 0:
                return 0.0, leverage, "vol_zero"
            scale = target_vol / realised_vol
            scale = max(0.0, min(scale, leverage))
            notional = equity * scale
            notional = self._apply_exposure_cap(notional, equity, leverage)
            return notional / price * self._reduce_size_mult, leverage, None

        if sizing["type"] == "fixed-amount":
            amount = float(params.get("amount_usd", 1000))
            amount = self._apply_exposure_cap(amount, equity, leverage)
            return amount / price * self._reduce_size_mult, leverage, None

        return 0.0, leverage, "unknown_sizing_type"

    def _apply_exposure_cap(self, notional: float, equity: float, leverage: int) -> float:
        """Cap notional by max-exposure node if present.

        Catalog spec: `max_gross_pct` (default 100, range 1-500) — the
        max gross notional as a percentage of equity. Previously this
        node was tagged "risk" by the compiler but the engine never
        read it (finding 4 in the LLM-to-IR audit). Now it's honoured.

        Returns the (possibly capped) notional. Tracks the cap-hit
        count so the user can see how often max-exposure is binding.
        """
        max_exp_cfgs = [
            r for r in self._ir_dict.get("risk", []) if r["type"] == "max-exposure"
        ]
        if not max_exp_cfgs:
            return notional
        params = max_exp_cfgs[0].get("params") or {}
        max_gross_pct = float(params.get("max_gross_pct", 100))
        cap = equity * (max_gross_pct / 100.0)
        if notional > cap:
            self._diag_blocked_max_exposure += 1
            return cap
        return notional

    def _compute_stop(self, direction: str, entry_price: float) -> float | None:
        stop_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "stop-loss"]
        if not stop_cfgs:
            return None
        params = stop_cfgs[0]["params"]
        dynamic_price = self._dynamic_risk_price(
            stop_cfgs[0],
            direction,
            kind="stop",
            strict_reference=entry_price,
        )
        if dynamic_price is not None:
            return dynamic_price
        tick_price = self._risk_tick_price(
            stop_cfgs[0],
            direction,
            kind="loss",
            entry_price=entry_price,
        )
        if tick_price is not None:
            return tick_price
        if params.get("type", "fixed_pct") in {"pine_price", "pine_ticks"}:
            return None
        if params.get("type", "fixed_pct") == "atr_based":
            atr_mult = float(params.get("atr_multiplier", 2))
            atr_vars = [k for k in self._vars if k.endswith("__atr")]
            if not atr_vars:
                dist = 0.03
            else:
                atr_val = self._vars[atr_vars[0]]
                dist = (atr_mult * atr_val) / entry_price if atr_val > 0 else 0.03
        else:
            dist = float(params.get("distance", 3)) / 100

        return entry_price * (1 - dist) if direction == "long" else entry_price * (1 + dist)

    def _compute_tp(self, direction: str, entry_price: float, stop_price: float | None) -> float | None:
        tp_cfgs = [r for r in self._ir_dict.get("risk", []) if r["type"] == "take-profit"]
        if not tp_cfgs:
            return None
        params = tp_cfgs[0]["params"]
        dynamic_price = self._dynamic_risk_price(
            tp_cfgs[0],
            direction,
            kind="take_profit",
            strict_reference=entry_price,
        )
        if dynamic_price is not None:
            return dynamic_price
        tick_price = self._risk_tick_price(
            tp_cfgs[0],
            direction,
            kind="profit",
            entry_price=entry_price,
        )
        if tick_price is not None:
            return tick_price
        if params.get("type", "fixed_pct") in {"pine_price", "pine_ticks"}:
            return None
        if params.get("type", "fixed_pct") == "r_multiple" and stop_price is not None:
            r_mult = float(params.get("r_multiple", 2))
            risk = abs(entry_price - stop_price)
            return entry_price + r_mult * risk if direction == "long" else entry_price - r_mult * risk
        dist = float(params.get("distance", 6)) / 100
        return entry_price * (1 + dist) if direction == "long" else entry_price * (1 - dist)

    def _refresh_dynamic_risk_prices(self, direction: str) -> None:
        """Refresh Pine-imported price brackets while a position is open."""
        stop_cfg = next((r for r in self._ir_dict.get("risk", []) if r["type"] == "stop-loss"), None)
        if (
            stop_cfg
            and self._open_position_meta
            and not self._open_position_meta.get("sl_locked_by_llm", False)
        ):
            dynamic_stop = self._dynamic_risk_price(
                stop_cfg,
                direction,
                kind="stop",
                strict_reference=None,
            )
            if dynamic_stop is not None:
                self._stop_loss_price = dynamic_stop
                self._open_position_meta["stop_loss"] = dynamic_stop
            else:
                entry_price = float(self._open_position_meta.get("entry_price") or 0.0)
                tick_stop = self._risk_tick_price(
                    stop_cfg,
                    direction,
                    kind="loss",
                    entry_price=entry_price,
                )
                if tick_stop is not None:
                    self._stop_loss_price = tick_stop
                    self._open_position_meta["stop_loss"] = tick_stop

        tp_cfg = next((r for r in self._ir_dict.get("risk", []) if r["type"] == "take-profit"), None)
        if (
            tp_cfg
            and self._open_position_meta
            and not self._open_position_meta.get("tp_locked_by_llm", False)
        ):
            dynamic_tp = self._dynamic_risk_price(
                tp_cfg,
                direction,
                kind="take_profit",
                strict_reference=None,
            )
            if dynamic_tp is not None:
                self._take_profit_price = dynamic_tp
                self._open_position_meta["take_profit"] = dynamic_tp
            else:
                entry_price = float(self._open_position_meta.get("entry_price") or 0.0)
                tick_tp = self._risk_tick_price(
                    tp_cfg,
                    direction,
                    kind="profit",
                    entry_price=entry_price,
                )
                if tick_tp is not None:
                    self._take_profit_price = tick_tp
                    self._open_position_meta["take_profit"] = tick_tp

    def _dynamic_risk_price(
        self,
        cfg: dict[str, Any],
        direction: str,
        *,
        kind: str,
        strict_reference: float | None,
    ) -> float | None:
        if kind == "stop":
            suffix = "stop_price"
        else:
            suffix = "take_profit_price"
        var_keys = (f"{direction}_{suffix}_var", f"{suffix}_var")
        for key in var_keys:
            var = cfg.get(key)
            if not var or var not in self._vars:
                continue
            try:
                price = float(self._vars[var])
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            if strict_reference and strict_reference > 0:
                if kind == "stop":
                    if direction == "long" and price >= strict_reference:
                        continue
                    if direction == "short" and price <= strict_reference:
                        continue
                else:
                    if direction == "long" and price <= strict_reference:
                        continue
                    if direction == "short" and price >= strict_reference:
                        continue
            return price
        return None


class _ManualIndicator:
    """Stand-in for indicators we compute manually (volume-sma, formula, etc.).

    Reports as initialized=False until on_bar fills its value, then True.
    Not registered with NautilusTrader's bar pipeline.
    """

    def __init__(self) -> None:
        self.initialized = True


class _SyntheticBar:
    """Bar stand-in for per-feed history slots in multi-feed strategies.

    Nautilus's `Bar` is a Cython-compiled struct tied to a specific
    BarType subscription. In multi-feed master-clock alignment we only
    subscribe Nautilus to the master feed but still need per-feed
    OHLCV history for indicators sourced from a non-master feed. This
    type ducks-types like a Bar for the float-coercion paths used by
    the manual-indicator math (`float(bar.close)` etc.). It is NOT
    used by any code that calls Bar-specific methods (e.g. Nautilus's
    register_indicator_for_bars path), which is why the routing layer
    must compute non-master-feed indicators manually.
    """

    __slots__ = ("timestamp", "open", "high", "low", "close", "volume")

    def __init__(
        self, *, timestamp: Any,
        open: float, high: float, low: float, close: float, volume: float,
    ) -> None:
        self.timestamp = timestamp
        self.open = open
        self.high = high
        self.low = low
        self.close = close
        self.volume = volume


def ir_to_json(compiled: CompiledStrategy) -> str:
    import json

    return json.dumps(
        {
            "strategy_id": compiled.strategy_id,
            "asset_class": compiled.asset_class,
            "venue": compiled.venue,
            "symbols": compiled.symbols,
            "data_source": compiled.data_source,
            "adjustment_mode": compiled.adjustment_mode,
            "extended_hours": compiled.extended_hours,
            "stock_session": compiled.stock_session,
            "price_feeds": compiled.price_feeds,
            "constants": compiled.constants,
            "indicators": compiled.indicators,
            "conditions": compiled.conditions,
            "logic_gates": compiled.logic_gates,
            "signals": compiled.signals,
            "sizing": compiled.sizing,
            "risk": compiled.risk,
            "execution": compiled.execution,
            # Pine-custom nodes (Task 14.2). Empty for graphs without
            # custom snippets — the engine's _update_customs is a no-op
            # in that case so this stays additive.
            "customs": compiled.customs,
        }
    )
