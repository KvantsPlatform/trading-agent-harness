"""Live-vs-backtest learning loop: telemetry aggregation, cost calibration,
edge-decay detection, drift attribution, report orchestration, enforcement,
research artifacts, and closed-loop reoptimization.

Note: the monorepo's ``scheduler.py`` (the product's periodic learning-snapshot
cron loop, which depended on product routers) is intentionally NOT vendored in
the standalone harness. Callers drive the learning cycle themselves:
build telemetry (``telemetry.build_strategy_telemetry``), build a report
(``report.build_learning_report``), derive enforcement
(``enforcement.enforcement_from_report``), and optionally trigger
reoptimization (``reopt_trigger.trigger_reoptimization``).
"""
