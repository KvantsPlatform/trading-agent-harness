"""Harness configuration — the standalone replacement for the product's app.config.

Vendored modules import ``DATA_DIR`` / ``SHARED_DIR`` / ``DATABASE_URL`` from
here.  New harness code (CLI / MCP / API) reads ``HARNESS_*`` environment
variables; vendored code keeps its original env vars (``KVANTS_FORCE_SYNTHETIC``,
per-venue credential vars, …) untouched.
"""
from __future__ import annotations

import os
from pathlib import Path

# Load a .env file if python-dotenv is available and a .env exists.  No hard
# dotenv requirement at runtime — everything works from plain env vars.
try:
    from dotenv import load_dotenv

    load_dotenv()  # cwd (and parents via find_dotenv semantics of default path)
except Exception:  # noqa: BLE001 - dotenv is optional
    pass

# Repo root when running from a checkout (harness_core/config.py -> repo root),
# else the current working directory.
_pkg_parent = Path(__file__).resolve().parent.parent
BASE_DIR = _pkg_parent if (_pkg_parent / "pyproject.toml").exists() else Path.cwd()

# Writable data root: parquet OHLCV cache, sqlite DB, brain storage,
# signal-logger duckdb, stock cache.
DATA_DIR = Path(os.getenv("HARNESS_DATA_DIR", "~/.trading-agent-harness")).expanduser()
DATA_DIR.mkdir(parents=True, exist_ok=True)

_raw_db_url = os.getenv("HARNESS_DATABASE_URL", f"sqlite:///{DATA_DIR / 'harness.db'}")
# SQLAlchemy 2.x rejects the legacy `postgres://` scheme some hosts hand out.
if _raw_db_url.startswith("postgres://"):
    _raw_db_url = "postgresql://" + _raw_db_url[len("postgres://"):]
DATABASE_URL = _raw_db_url

# Compat shim: vendored modules do ``SHARED_DIR / "node-catalog.json"``.
# The catalog JSON ships inside the package at harness_core/catalog/data/.
SHARED_DIR = Path(
    os.getenv("HARNESS_CATALOG_DIR", str(Path(__file__).resolve().parent / "catalog" / "data"))
).expanduser()
