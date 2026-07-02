"""Smoke test: the ``harness`` CLI over subprocess.

Skips cleanly while the harness_cli slice has not landed yet
(pytest.importorskip). Each command must exit 0 and print JSON to stdout —
the CLI contract for agent consumption.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("harness_cli")

HARNESS_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = HARNESS_ROOT / "examples"


def _run_cli(*args: str, timeout: int = 180) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(HARNESS_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    code = (
        "import sys; sys.argv = ['harness'] + sys.argv[1:]; "
        "from harness_cli.main import main; raise SystemExit(main())"
    )
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        cwd=str(HARNESS_ROOT),
    )


def _stdout_json(proc: subprocess.CompletedProcess):
    assert proc.returncode == 0, f"exit={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostic path
        raise AssertionError(f"CLI stdout is not JSON: {exc}\nstdout={proc.stdout!r}") from exc


def test_catalog_list():
    payload = _stdout_json(_run_cli("catalog", "list"))
    text = json.dumps(payload)
    # The node catalog must surface well-known node types.
    assert "price-feed" in text
    assert "rsi" in text


def test_recipe_compile(tmp_path):
    recipe = EXAMPLES / "recipes" / "mean_reversion.json"
    payload = _stdout_json(_run_cli("recipe", "compile", str(recipe)))
    text = json.dumps(payload)
    assert "nodes" in text and "edges" in text


def test_graph_validate():
    graph = EXAMPLES / "graphs" / "ema-cross.json"
    payload = _stdout_json(_run_cli("graph", "validate", str(graph)))
    text = json.dumps(payload).lower()
    assert '"ok": true' in text or '"valid": true' in text, f"unexpected validate payload: {payload}"


def test_creation_benchmark():
    payload = _stdout_json(_run_cli("creation", "benchmark"))
    text = json.dumps(payload)
    assert "planted_edges_v1" in text or "cases" in text


def test_help_fast():
    proc = _run_cli("--help", timeout=30)
    # argparse prints usage and exits 0 for --help.
    assert proc.returncode == 0, proc.stderr
    assert "harness" in (proc.stdout + proc.stderr).lower()
