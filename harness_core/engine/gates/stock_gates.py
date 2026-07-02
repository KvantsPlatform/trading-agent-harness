"""Stock-specific validation gates (US-012).

Extends the engine's gate surface with checks that only apply to equities
traded via Alpaca: market-session alignment, data coverage, liquidity /
average daily volume, minimum price, shortability / easy-to-borrow,
fractional-share eligibility, account buying power, and pattern-day-
trader status.

The output is a structured :class:`StockValidationReport` that classifies
each issue as ``blocking``, ``warning``, or ``informational`` and carries
a machine-readable code plus a human remediation hint.  Callers — the
deploy preflight in :mod:`app.runtime.preflight` and the backtest router
in :mod:`app.routers.backtest` — gather the inputs from the DB once and
pass them in, so the gates themselves stay pure and trivially testable.

Determinism rule (memory: ``feedback_no_synthetic_data``): the gates
NEVER fabricate substitute data.  When required context is missing they
either downgrade to ``informational`` (e.g. no account snapshot ⇒ no
buying-power check) or surface a ``blocking`` issue (e.g. no coverage
row ⇒ ``DATA_COVERAGE_MISSING``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Literal

from harness_core.compiler.compiler import CompiledStrategy


__all__ = [
    "Severity",
    "StockValidationIssue",
    "StockValidationReport",
    "StockInstrumentMeta",
    "StockCoverageMeta",
    "StockAccountSnapshot",
    "MIN_PRICE_BLOCK_USD",
    "MIN_PRICE_WARN_USD",
    "MIN_ADV_BLOCK_USD",
    "MIN_ADV_WARN_USD",
    "MIN_BARS_BY_TIMEFRAME",
    "validate_stock_strategy",
    "detect_short_signals",
    "detect_fractional_intent",
]


Severity = Literal["blocking", "warning", "informational"]


# ─── Thresholds ─────────────────────────────────────────────────────────────

# Per-bar minimums for the sample-size gate. Daily strategies need
# ≥60 bars (~3 months) before the OOS test is statistically meaningful;
# minute strategies need ~10 trading days of data so RSI/MACD warm-up
# does not eat the whole window. Conservative on purpose — the engine's
# existing crypto-side ``_validation_gate`` enforces a 30-trade minimum
# downstream, so the bar-count check is a floor, not the ceiling.
MIN_BARS_BY_TIMEFRAME: dict[str, int] = {
    "1m": 3900,
    "5m": 780,
    "15m": 260,
    "30m": 130,
    "1h": 60,
    "2h": 30,
    "4h": 20,
    "1d": 60,
    "1w": 20,
}

# Penny-stock cutoff (Reg-T short cannot be located <$5 for many brokers;
# bid/ask spread crushes returns under $1).
MIN_PRICE_BLOCK_USD: float = 1.0
MIN_PRICE_WARN_USD: float = 5.0

# Average daily dollar volume thresholds — the gate proxies liquidity by
# ``mean(volume * close)`` over the coverage window.
MIN_ADV_BLOCK_USD: float = 100_000.0
MIN_ADV_WARN_USD: float = 5_000_000.0

# Pattern-day-trader minimum equity floor (FINRA Rule 4210).
PDT_MIN_EQUITY_USD: float = 25_000.0


# ─── Inputs ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class StockInstrumentMeta:
    """Subset of :class:`app.models.StockInstrument` the gates consume.

    Decoupled from the SQLAlchemy model so the gate suite can be unit-
    tested without spinning up the DB.  Routers build one of these per
    symbol before calling :func:`validate_stock_strategy`.
    """

    symbol: str
    tradable: bool = True
    status: str = "active"
    shortable: bool = False
    easy_to_borrow: bool = False
    fractionable: bool = False
    marginable: bool = False
    exchange: str = ""

    @classmethod
    def from_model(cls, instrument: Any) -> "StockInstrumentMeta":
        return cls(
            symbol=str(getattr(instrument, "symbol", "") or "").upper(),
            tradable=bool(getattr(instrument, "tradable", False)),
            status=str(getattr(instrument, "status", "") or "").lower(),
            shortable=bool(getattr(instrument, "shortable", False)),
            easy_to_borrow=bool(getattr(instrument, "easy_to_borrow", False)),
            fractionable=bool(getattr(instrument, "fractionable", False)),
            marginable=bool(getattr(instrument, "marginable", False)),
            exchange=str(getattr(instrument, "exchange", "") or ""),
        )


@dataclass(frozen=True)
class StockCoverageMeta:
    """Per-symbol slice of Alpaca cache coverage that the gates inspect."""

    symbol: str
    timeframe: str = "1d"
    feed: str = "iex"
    adjustment_mode: str = "raw"
    extended_hours: bool = False
    row_count: int = 0
    avg_dollar_volume: float | None = None
    last_close: float | None = None
    status: str = "ok"
    missing_intervals: tuple[dict[str, Any], ...] = ()

    @classmethod
    def from_model(cls, coverage: Any, *, avg_dollar_volume: float | None = None, last_close: float | None = None) -> "StockCoverageMeta":
        missing = tuple(coverage.missing_intervals()) if hasattr(coverage, "missing_intervals") else ()
        return cls(
            symbol=str(getattr(coverage, "symbol", "") or "").upper(),
            timeframe=str(getattr(coverage, "timeframe", "") or "1d"),
            feed=str(getattr(coverage, "feed", "") or "iex"),
            adjustment_mode=str(getattr(coverage, "adjustment_mode", "") or "raw"),
            extended_hours=bool(getattr(coverage, "extended_hours", False)),
            row_count=int(getattr(coverage, "row_count", 0) or 0),
            avg_dollar_volume=avg_dollar_volume,
            last_close=last_close,
            status=str(getattr(coverage, "status", "") or "ok").lower(),
            missing_intervals=missing,
        )


@dataclass(frozen=True)
class StockAccountSnapshot:
    """The slice of :class:`app.models.AlpacaAccountSnapshot` used here."""

    mode: str = "paper"
    status: str = ""
    buying_power: float | None = None
    cash: float | None = None
    portfolio_value: float | None = None
    pattern_day_trader: bool | None = None
    trading_blocked: bool | None = None
    transfers_blocked: bool | None = None
    account_blocked: bool | None = None

    @classmethod
    def from_model(cls, snap: Any) -> "StockAccountSnapshot":
        def _to_float(value: Any) -> float | None:
            try:
                return float(str(value).strip())
            except (TypeError, ValueError):
                return None

        return cls(
            mode=str(getattr(snap, "mode", "") or "paper").lower(),
            status=str(getattr(snap, "status", "") or "").upper(),
            buying_power=_to_float(getattr(snap, "buying_power", None)),
            cash=_to_float(getattr(snap, "cash", None)),
            portfolio_value=_to_float(getattr(snap, "portfolio_value", None)),
            pattern_day_trader=getattr(snap, "pattern_day_trader", None),
            trading_blocked=getattr(snap, "trading_blocked", None),
            transfers_blocked=getattr(snap, "transfers_blocked", None),
            account_blocked=getattr(snap, "account_blocked", None),
        )


# ─── Outputs ────────────────────────────────────────────────────────────────


@dataclass
class StockValidationIssue:
    code: str
    severity: Severity
    gate: str
    message: str
    remediation: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "gate": self.gate,
            "message": self.message,
            "remediation": self.remediation,
            "details": dict(self.details),
        }


@dataclass
class StockValidationReport:
    symbols: list[str] = field(default_factory=list)
    issues: list[StockValidationIssue] = field(default_factory=list)
    mode: str = "preflight"

    @property
    def blocking(self) -> list[StockValidationIssue]:
        return [i for i in self.issues if i.severity == "blocking"]

    @property
    def warnings(self) -> list[StockValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def informational(self) -> list[StockValidationIssue]:
        return [i for i in self.issues if i.severity == "informational"]

    @property
    def passed(self) -> bool:
        """Pass = no blocking issues. Warnings/informational do not block."""
        return not self.blocking

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "mode": self.mode,
            "symbols": list(self.symbols),
            "blocking": [i.to_dict() for i in self.blocking],
            "warnings": [i.to_dict() for i in self.warnings],
            "informational": [i.to_dict() for i in self.informational],
            "issues": [i.to_dict() for i in self.issues],
        }


# ─── Detection helpers ──────────────────────────────────────────────────────


def detect_short_signals(compiled: CompiledStrategy) -> dict[str, Any]:
    """Identify whether the compiled strategy uses long or short entries.

    ``flip-position`` signals carry both a long and short trigger wire —
    only the wires that are actually connected count.  An unwired
    short_trigger on a flip node means the engine can never enter short,
    so the gate must NOT treat the node as short-capable.
    """

    short_ids: list[str] = []
    long_ids: list[str] = []
    for sig in compiled.signals:
        direction = str(sig.get("direction") or "").lower()
        node_id = str(sig.get("id") or "")
        action = str(sig.get("action") or "").lower()
        if action == "exit":
            # Exit-short closes an existing short position; it does not
            # imply the strategy ever opens one.
            continue
        if direction == "short":
            short_ids.append(node_id)
        elif direction == "long":
            long_ids.append(node_id)
        elif direction == "flip":
            if sig.get("short_trigger_var"):
                short_ids.append(node_id)
            if sig.get("long_trigger_var"):
                long_ids.append(node_id)
    return {
        "has_short": bool(short_ids),
        "has_long": bool(long_ids),
        "short_signal_ids": short_ids,
        "long_signal_ids": long_ids,
        "long_only": bool(long_ids) and not short_ids,
        "short_only": bool(short_ids) and not long_ids,
    }


def detect_fractional_intent(compiled: CompiledStrategy) -> bool:
    """Heuristic: do the sizing/execution nodes likely produce fractional shares?

    Returns True for the common case (notional / percentage / ATR /
    volatility sizing) where the engine will round to whole shares and
    the user expects fractional support.  Returns False when sizing
    explicitly emits whole-share quantities.
    """

    for sz in compiled.sizing:
        node_type = str(sz.get("type") or "")
        params = sz.get("params") or {}
        mode = str(params.get("mode") or params.get("unit") or "").lower()
        if mode in {"shares", "share", "qty", "quantity"}:
            continue
        if node_type in {
            "fixed-percentage",
            "atr-based-sizing",
            "volatility-target",
            "fixed-amount",
        }:
            return True
    for ex in compiled.execution:
        params = ex.get("params") or {}
        if str(params.get("type") or "").lower() in {"notional", "dollar"}:
            return True
    return False


def _coerce_capital(capital_usd: float | None, account: StockAccountSnapshot | None) -> float | None:
    if capital_usd is not None:
        try:
            return float(capital_usd)
        except (TypeError, ValueError):
            return None
    if account is not None and account.portfolio_value is not None:
        return account.portfolio_value
    return None


# ─── Validation ─────────────────────────────────────────────────────────────


def validate_stock_strategy(
    compiled: CompiledStrategy,
    *,
    instruments: dict[str, StockInstrumentMeta] | None = None,
    coverage: dict[str, StockCoverageMeta] | None = None,
    account: StockAccountSnapshot | None = None,
    capital_usd: float | None = None,
    mode: str = "preflight",
    backtest_metrics: dict[str, Any] | None = None,
) -> StockValidationReport:
    """Run every stock-specific gate and assemble the report.

    Args:
        compiled: The IR for the stock strategy.  Non-stock strategies
            short-circuit with an empty report (the deploy/backtest path
            still calls the gate for every graph to keep the surface
            uniform).
        instruments: Symbol → :class:`StockInstrumentMeta` map.  Missing
            entries surface as a blocking ``UNKNOWN_SYMBOL`` issue.
        coverage: Symbol → :class:`StockCoverageMeta` map of cached
            Alpaca bars.  Missing entries surface as blocking
            ``DATA_COVERAGE_MISSING`` issues.
        account: Optional Alpaca account snapshot used for buying-power
            and PDT checks.  ``None`` ⇒ those gates are informational.
        capital_usd: Capital the user is staking in this run (preflight)
            or the strategy's initial capital (backtest).
        mode: Free-form label propagated into the report; routers pass
            "preflight" or "backtest" so the UI can render the right
            verb.
        backtest_metrics: Optional metrics dict from a recent backtest;
            used to enrich the sample-size gate when called from the
            backtest path.

    Returns: A :class:`StockValidationReport` with the issues classified
        by severity.  ``passed`` mirrors "no blocking issues".
    """

    report = StockValidationReport(mode=mode)
    if compiled.asset_class != "stock":
        return report

    symbols = sorted({s.upper() for s in compiled.symbols if s}) or _symbols_from_feeds(compiled)
    report.symbols = list(symbols)
    if not symbols:
        report.issues.append(
            StockValidationIssue(
                code="MISSING_SYMBOL",
                severity="blocking",
                gate="symbol",
                message="Stock strategy has no symbol on any price-feed node.",
                remediation="Set a symbol on the price-feed node (and in graph metadata.symbols) before running validation.",
            )
        )
        return report

    instruments = {k.upper(): v for k, v in (instruments or {}).items()}
    coverage = {k.upper(): v for k, v in (coverage or {}).items()}

    short_info = detect_short_signals(compiled)
    fractional_intent = detect_fractional_intent(compiled)
    effective_capital = _coerce_capital(capital_usd, account)

    # ── Account / PDT (account-level — runs once, not per symbol)
    _eval_account(report, account=account, capital_usd=effective_capital, mode=mode)

    # ── Adjustment mode is a global informational note for stock graphs
    _eval_adjustment_mode(report, compiled)

    # ── Per-symbol gates
    for symbol in symbols:
        inst = instruments.get(symbol)
        cov = coverage.get(symbol)
        _eval_symbol(
            report,
            symbol=symbol,
            instrument=inst,
            coverage=cov,
            compiled=compiled,
            short_info=short_info,
            fractional_intent=fractional_intent,
            backtest_metrics=backtest_metrics,
        )

    return report


def _symbols_from_feeds(compiled: CompiledStrategy) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for feed in compiled.price_feeds:
        params = feed.get("params") or {}
        sym = str(params.get("symbol") or params.get("asset") or "").strip().upper()
        if sym and sym not in seen:
            out.append(sym)
            seen.add(sym)
    return out


def _eval_account(
    report: StockValidationReport,
    *,
    account: StockAccountSnapshot | None,
    capital_usd: float | None,
    mode: str,
) -> None:
    if account is None:
        report.issues.append(
            StockValidationIssue(
                code="NO_ACCOUNT_SNAPSHOT",
                severity="informational",
                gate="account",
                message="No Alpaca account snapshot is attached; buying-power and PDT gates were skipped.",
                remediation="Verify the broker credential to refresh the account snapshot before live deployment.",
            )
        )
        return

    if account.account_blocked:
        report.issues.append(
            StockValidationIssue(
                code="ACCOUNT_BLOCKED",
                severity="blocking",
                gate="account",
                message="Alpaca account is flagged as blocked.",
                remediation="Contact Alpaca to resolve the account block before deploying.",
                details={"account_blocked": True, "status": account.status},
            )
        )
    if account.trading_blocked:
        report.issues.append(
            StockValidationIssue(
                code="TRADING_BLOCKED",
                severity="blocking",
                gate="account",
                message="Alpaca account has trading_blocked=True.",
                remediation="Re-verify the credential and clear any holds on the account before deploying.",
                details={"trading_blocked": True},
            )
        )
    if account.transfers_blocked:
        report.issues.append(
            StockValidationIssue(
                code="TRANSFERS_BLOCKED",
                severity="warning",
                gate="account",
                message="Alpaca account has transfers_blocked=True — funding actions will fail.",
                remediation="Resolve the transfer hold; trading can still proceed but funding actions cannot.",
                details={"transfers_blocked": True},
            )
        )

    # Buying power
    if capital_usd is not None and account.buying_power is not None:
        if capital_usd > account.buying_power:
            report.issues.append(
                StockValidationIssue(
                    code="INSUFFICIENT_BUYING_POWER",
                    severity="blocking",
                    gate="buying_power",
                    message=(
                        f"Requested capital ${capital_usd:,.2f} exceeds Alpaca buying power "
                        f"${account.buying_power:,.2f}."
                    ),
                    remediation="Reduce the requested capital or deposit funds into the Alpaca account before deploying.",
                    details={"capital_usd": capital_usd, "buying_power": account.buying_power},
                )
            )
        elif capital_usd > 0.9 * account.buying_power:
            report.issues.append(
                StockValidationIssue(
                    code="HIGH_BUYING_POWER_UTILISATION",
                    severity="warning",
                    gate="buying_power",
                    message=(
                        f"Requested capital uses {capital_usd / account.buying_power:.0%} of available buying power."
                    ),
                    remediation="Leave headroom above 90% so margin calls and slippage do not break order submission.",
                    details={"capital_usd": capital_usd, "buying_power": account.buying_power},
                )
            )

    # Pattern day trader — only flags when live or paper-with-live-credential
    if account.pattern_day_trader:
        # PDT only bites when equity is below the FINRA floor.  We use
        # portfolio_value as the equity proxy; cash on its own is not the
        # right number (margin equity drives the rule).
        equity = account.portfolio_value if account.portfolio_value is not None else (capital_usd or 0.0)
        below_floor = equity < PDT_MIN_EQUITY_USD
        severity: Severity = "blocking" if (mode == "live" and below_floor) else "warning"
        message = (
            "Account is flagged pattern_day_trader=True"
            + (f" and equity ${equity:,.2f} is below the $25k FINRA floor." if below_floor else ".")
        )
        report.issues.append(
            StockValidationIssue(
                code="PATTERN_DAY_TRADER",
                severity=severity,
                gate="pdt",
                message=message,
                remediation=(
                    "Bring equity above $25k or limit day trades to fewer than 4 in any rolling 5 business days."
                ),
                details={
                    "pattern_day_trader": True,
                    "equity": equity,
                    "floor": PDT_MIN_EQUITY_USD,
                },
            )
        )


def _eval_adjustment_mode(report: StockValidationReport, compiled: CompiledStrategy) -> None:
    mode = (compiled.adjustment_mode or "").strip().lower() or "raw"
    canonical = mode
    if mode in {"all", "split_dividend_adjusted"}:
        canonical = "split_dividend_adjusted"
    if mode == "raw":
        report.issues.append(
            StockValidationIssue(
                code="RAW_ADJUSTMENT_MODE",
                severity="warning",
                gate="adjustment_mode",
                message="Backtest is using raw bars — splits and dividends will distort returns.",
                remediation="Switch the price-feed adjustment to 'all' (split + dividend adjusted) for production runs.",
                details={"adjustment_mode": mode},
            )
        )
    else:
        report.issues.append(
            StockValidationIssue(
                code="ADJUSTMENT_MODE_NOTE",
                severity="informational",
                gate="adjustment_mode",
                message=f"Backtest uses adjustment mode '{canonical}'.",
                remediation="Live trading prices are unadjusted; expect divergence around corporate actions.",
                details={"adjustment_mode": canonical},
            )
        )


def _eval_symbol(
    report: StockValidationReport,
    *,
    symbol: str,
    instrument: StockInstrumentMeta | None,
    coverage: StockCoverageMeta | None,
    compiled: CompiledStrategy,
    short_info: dict[str, Any],
    fractional_intent: bool,
    backtest_metrics: dict[str, Any] | None,
) -> None:
    # ── Tradability / metadata
    if instrument is None:
        report.issues.append(
            StockValidationIssue(
                code="UNKNOWN_SYMBOL",
                severity="blocking",
                gate="instrument",
                message=f"No Alpaca instrument metadata is available for {symbol}.",
                remediation=(
                    "Sync the Alpaca instrument catalog (POST /api/stocks/alpaca/instruments/sync) "
                    "or pick a tradable symbol before deploying."
                ),
                details={"symbol": symbol},
            )
        )
    else:
        if not instrument.tradable:
            report.issues.append(
                StockValidationIssue(
                    code="SYMBOL_NOT_TRADABLE",
                    severity="blocking",
                    gate="instrument",
                    message=f"{symbol} is not tradable on Alpaca.",
                    remediation="Pick a different symbol or wait for Alpaca to re-list it.",
                    details={"symbol": symbol, "status": instrument.status},
                )
            )
        if instrument.status and instrument.status not in {"active", "ok"}:
            report.issues.append(
                StockValidationIssue(
                    code="SYMBOL_INACTIVE",
                    severity="blocking",
                    gate="instrument",
                    message=f"{symbol} is inactive on Alpaca (status={instrument.status}).",
                    remediation="Pick an active symbol.",
                    details={"symbol": symbol, "status": instrument.status},
                )
            )

        # ── Shortability — only matters if the strategy actually shorts
        if short_info["has_short"]:
            if not instrument.shortable:
                report.issues.append(
                    StockValidationIssue(
                        code="SHORTING_NOT_ALLOWED",
                        severity="blocking",
                        gate="shortability",
                        message=(
                            f"Strategy contains short entries on {symbol}, but Alpaca reports the asset "
                            "is not shortable."
                        ),
                        remediation=(
                            "Pick a shortable symbol, remove the short signal nodes, or switch the asset to one "
                            "Alpaca marks shortable=True."
                        ),
                        details={
                            "symbol": symbol,
                            "shortable": False,
                            "short_signal_ids": list(short_info["short_signal_ids"]),
                        },
                    )
                )
            elif not instrument.easy_to_borrow:
                report.issues.append(
                    StockValidationIssue(
                        code="HARD_TO_BORROW",
                        severity="warning",
                        gate="shortability",
                        message=(
                            f"{symbol} is shortable but not on Alpaca's easy-to-borrow list; "
                            "locate fees and forced buy-ins are likely."
                        ),
                        remediation="Tune position sizing to absorb locate fees, or pick an easy-to-borrow symbol.",
                        details={"symbol": symbol, "shortable": True, "easy_to_borrow": False},
                    )
                )

        # ── Fractional eligibility
        if fractional_intent and not instrument.fractionable:
            report.issues.append(
                StockValidationIssue(
                    code="FRACTIONAL_NOT_SUPPORTED",
                    severity="warning",
                    gate="fractional",
                    message=(
                        f"Sizing produces fractional share counts but {symbol} is not fractionable on Alpaca; "
                        "orders will be rounded to whole shares."
                    ),
                    remediation=(
                        "Switch to share-count sizing, accept rounding, or pick a fractionable symbol."
                    ),
                    details={"symbol": symbol, "fractionable": False},
                )
            )

    # ── Data coverage
    if coverage is None:
        report.issues.append(
            StockValidationIssue(
                code="DATA_COVERAGE_MISSING",
                severity="blocking",
                gate="data_coverage",
                message=f"No Alpaca data coverage is recorded for {symbol}.",
                remediation=(
                    "Start a backfill via POST /api/stocks/alpaca/history/backfills for the symbol, timeframe, "
                    "feed, and adjustment mode this strategy uses."
                ),
                details={"symbol": symbol},
            )
        )
    else:
        feed_params = _feed_params_for_symbol(compiled, symbol)
        requested_extended = bool(feed_params.get("extended_hours", compiled.extended_hours))
        requested_adjustment = _normalise_adjustment(
            feed_params.get("adjustment")
            or feed_params.get("adjustment_mode")
            or compiled.adjustment_mode
        )
        coverage_adjustment = _normalise_adjustment(coverage.adjustment_mode)

        # Session alignment — coverage extended_hours flag must match
        # the requested extended_hours.
        if requested_extended and not coverage.extended_hours:
            report.issues.append(
                StockValidationIssue(
                    code="EXTENDED_HOURS_COVERAGE_MISSING",
                    severity="blocking",
                    gate="market_session",
                    message=(
                        f"Strategy requests extended-hours bars for {symbol}, but the cached coverage is "
                        "regular-session only."
                    ),
                    remediation=(
                        "Backfill the extended-hours window before retrying, or disable extended_hours on the "
                        "price-feed node."
                    ),
                    details={"symbol": symbol, "requested_extended_hours": True, "coverage_extended_hours": False},
                )
            )
        elif not requested_extended and coverage.extended_hours:
            report.issues.append(
                StockValidationIssue(
                    code="EXTENDED_HOURS_COVERAGE_OVERSHOOT",
                    severity="informational",
                    gate="market_session",
                    message=(
                        f"Cached {symbol} coverage includes extended hours but the strategy runs regular-session "
                        "only — the session filter will drop those bars."
                    ),
                    remediation="No action needed; expect lower bar counts than the cache row count.",
                    details={"symbol": symbol},
                )
            )

        # Adjustment alignment
        if requested_adjustment and requested_adjustment != coverage_adjustment:
            report.issues.append(
                StockValidationIssue(
                    code="ADJUSTMENT_MODE_MISMATCH",
                    severity="warning",
                    gate="adjustment_mode",
                    message=(
                        f"Strategy requests adjustment '{requested_adjustment}' for {symbol} but the cache "
                        f"holds '{coverage_adjustment}'."
                    ),
                    remediation="Backfill the requested adjustment mode, or align the price-feed node with the cache.",
                    details={
                        "symbol": symbol,
                        "requested": requested_adjustment,
                        "coverage": coverage_adjustment,
                    },
                )
            )

        # Coverage status
        if coverage.status in {"partial", "failed", "pending"}:
            report.issues.append(
                StockValidationIssue(
                    code="DATA_COVERAGE_PARTIAL",
                    severity="warning",
                    gate="data_coverage",
                    message=(
                        f"Alpaca coverage for {symbol} is {coverage.status}; "
                        f"{len(coverage.missing_intervals)} missing interval(s) recorded."
                    ),
                    remediation="Rerun the backfill or extend the window to fill the gaps before relying on the backtest.",
                    details={
                        "symbol": symbol,
                        "status": coverage.status,
                        "missing_intervals": list(coverage.missing_intervals),
                    },
                )
            )

        # Sample size
        min_bars = MIN_BARS_BY_TIMEFRAME.get(coverage.timeframe.lower(), 60)
        if coverage.row_count < min_bars:
            report.issues.append(
                StockValidationIssue(
                    code="INSUFFICIENT_DATA",
                    severity="blocking",
                    gate="sample_size",
                    message=(
                        f"Cached coverage for {symbol} {coverage.timeframe} holds {coverage.row_count} bars "
                        f"but the gate requires ≥{min_bars}."
                    ),
                    remediation=(
                        f"Backfill more history for {symbol} {coverage.timeframe} (need at least "
                        f"{min_bars - coverage.row_count} more bars)."
                    ),
                    details={
                        "symbol": symbol,
                        "timeframe": coverage.timeframe,
                        "row_count": coverage.row_count,
                        "min_bars": min_bars,
                    },
                )
            )

        # Min price
        if coverage.last_close is not None:
            if coverage.last_close < MIN_PRICE_BLOCK_USD:
                report.issues.append(
                    StockValidationIssue(
                        code="PRICE_BELOW_MIN",
                        severity="blocking",
                        gate="min_price",
                        message=(
                            f"{symbol} last close ${coverage.last_close:,.4f} is below the ${MIN_PRICE_BLOCK_USD:.2f} "
                            "penny-stock floor."
                        ),
                        remediation="Pick a higher-priced symbol; sub-$1 names have unreliable spreads and brokers often block them.",
                        details={"symbol": symbol, "last_close": coverage.last_close, "min_block_usd": MIN_PRICE_BLOCK_USD},
                    )
                )
            elif coverage.last_close < MIN_PRICE_WARN_USD:
                report.issues.append(
                    StockValidationIssue(
                        code="PRICE_BELOW_REG_T",
                        severity="warning",
                        gate="min_price",
                        message=(
                            f"{symbol} last close ${coverage.last_close:,.2f} is under the $5 Reg-T short floor — "
                            "shorting may be blocked and slippage will be high."
                        ),
                        remediation="Prefer symbols trading above $5 for live execution, especially for short strategies.",
                        details={"symbol": symbol, "last_close": coverage.last_close, "min_warn_usd": MIN_PRICE_WARN_USD},
                    )
                )

        # Liquidity / ADV
        if coverage.avg_dollar_volume is not None:
            if coverage.avg_dollar_volume < MIN_ADV_BLOCK_USD:
                report.issues.append(
                    StockValidationIssue(
                        code="LIQUIDITY_TOO_LOW",
                        severity="blocking",
                        gate="liquidity",
                        message=(
                            f"{symbol} average daily $ volume "
                            f"${coverage.avg_dollar_volume:,.0f} is below the ${MIN_ADV_BLOCK_USD:,.0f} floor."
                        ),
                        remediation="Pick a more liquid symbol; sub-$100k ADV names are essentially un-executable in size.",
                        details={"symbol": symbol, "avg_dollar_volume": coverage.avg_dollar_volume},
                    )
                )
            elif coverage.avg_dollar_volume < MIN_ADV_WARN_USD:
                report.issues.append(
                    StockValidationIssue(
                        code="LIQUIDITY_LOW",
                        severity="warning",
                        gate="liquidity",
                        message=(
                            f"{symbol} average daily $ volume ${coverage.avg_dollar_volume:,.0f} "
                            f"is below the ${MIN_ADV_WARN_USD:,.0f} comfort threshold."
                        ),
                        remediation="Size positions conservatively or pick a more liquid symbol.",
                        details={"symbol": symbol, "avg_dollar_volume": coverage.avg_dollar_volume},
                    )
                )

    # ── Backtest sample-size when metrics are present
    if backtest_metrics is not None:
        trade_count = int(backtest_metrics.get("trade_count") or 0)
        min_trades = 20
        if trade_count and trade_count < min_trades:
            report.issues.append(
                StockValidationIssue(
                    code="TRADE_SAMPLE_LOW",
                    severity="warning",
                    gate="sample_size",
                    message=(
                        f"Backtest produced {trade_count} trades on {symbol}; ≥{min_trades} is "
                        "the minimum for statistical confidence."
                    ),
                    remediation="Lower the entry threshold, lengthen the backtest range, or accept the wide CI.",
                    details={"symbol": symbol, "trade_count": trade_count, "min_trades": min_trades},
                )
            )


# ─── Helpers ────────────────────────────────────────────────────────────────


def _feed_params_for_symbol(compiled: CompiledStrategy, symbol: str) -> dict[str, Any]:
    for feed in compiled.price_feeds:
        params = feed.get("params") or {}
        candidate = str(params.get("symbol") or params.get("asset") or "").strip().upper()
        if candidate == symbol:
            return params
    return {}


def _normalise_adjustment(value: Any) -> str:
    candidate = str(value or "").strip().lower()
    if not candidate:
        return ""
    if candidate in {"all", "split_dividend_adjusted"}:
        return "split_dividend_adjusted"
    return candidate
