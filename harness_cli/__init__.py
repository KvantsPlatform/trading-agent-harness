"""harness_cli — the ``harness`` console entry point.

Reworked from the legacy Kvants agent CLI (``kvants_cli.py``): verb names,
JSON-to-stdout output, and the 0/1/2/3 exit-code contract are preserved, but
every backend HTTP call now runs in-process against ``harness_core.api``.
"""
