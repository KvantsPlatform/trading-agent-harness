"""Smoke test: every harness_core module imports cleanly.

Walks the harness_core package and imports every module. Optional third-party
dependencies (talib, optuna) are allowed to be absent — a module failing with
ModuleNotFoundError on one of those is recorded as skipped, anything else is a
hard failure.
"""
from __future__ import annotations

import importlib
import pkgutil

import harness_core

# Optional accelerators / extras that are not hard dependencies of the harness.
_OPTIONAL_THIRD_PARTY = {"talib", "optuna"}


def _walk_module_names() -> list[str]:
    names = ["harness_core"]
    for info in pkgutil.walk_packages(harness_core.__path__, prefix="harness_core."):
        names.append(info.name)
    return names


def test_import_every_harness_core_module():
    failures: list[tuple[str, str]] = []
    skipped: list[tuple[str, str]] = []
    imported = 0

    for name in _walk_module_names():
        try:
            importlib.import_module(name)
            imported += 1
        except ModuleNotFoundError as exc:
            if exc.name in _OPTIONAL_THIRD_PARTY:
                skipped.append((name, exc.name))
            else:
                failures.append((name, f"{type(exc).__name__}: {exc}"))
        except Exception as exc:  # noqa: BLE001 - collect everything, report once
            failures.append((name, f"{type(exc).__name__}: {exc}"))

    assert not failures, "modules failed to import:\n" + "\n".join(
        f"  {mod}: {err}" for mod, err in failures
    )
    # Sanity: the walk actually covered the package, not an empty namespace.
    assert imported > 50, f"only {imported} modules imported — package walk looks broken"


def test_top_level_subpackages_present():
    expected = [
        "harness_core.compiler",
        "harness_core.engine",
        "harness_core.brain",
        "harness_core.pine_parser",
        "harness_core.pine_importer",
        "harness_core.exporters",
        "harness_core.data_service",
        "harness_core.catalog",
        "harness_core.config",
        "harness_core.models",
        "harness_core.api",
        "harness_core.templates",
    ]
    for name in expected:
        importlib.import_module(name)
