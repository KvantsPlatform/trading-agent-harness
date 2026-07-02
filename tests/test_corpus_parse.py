"""Task 19.1 — Pine corpus regression test.

Asserts that at least 90% of corpus entries marked ``expected == "imports"``
are accepted by the Pine v6 parser. The corpus lives in
``backend/tests/fixtures/pine/`` with metadata at
``backend/tests/fixtures/pine_corpus.json``.

The plan calls for a 50+-entry corpus; this is a curated 15-entry starting
point. See the ``_followup`` field of ``pine_corpus.json`` for the path to
expanding the corpus over time.
"""
from __future__ import annotations

import json
from pathlib import Path

from harness_core.pine_parser.errors import ParseError
from harness_core.pine_parser.lexer import tokenize
from harness_core.pine_parser.parser import Parser


CORPUS_DIR = Path(__file__).parent / "fixtures" / "pine"
CORPUS_META = json.loads((CORPUS_DIR.parent / "pine_corpus.json").read_text())


def test_corpus_dir_exists_and_metadata_aligns():
    assert CORPUS_DIR.is_dir(), f"Pine corpus directory missing: {CORPUS_DIR}"
    pine_files = {p.name for p in CORPUS_DIR.glob("*.pine")}
    meta_files = {m["name"] for m in CORPUS_META["entries"]}
    # Each metadata entry must point at a real file.
    missing = meta_files - pine_files
    assert not missing, f"Corpus metadata references missing files: {missing}"


def test_corpus_parse_rate_meets_90pct():
    expected_imports = [
        m for m in CORPUS_META["entries"] if m["expected"] == "imports"
    ]
    assert expected_imports, "Corpus has no entries marked expected=imports"

    passed: list[str] = []
    failed: list[tuple[str, str]] = []
    for meta in expected_imports:
        path = CORPUS_DIR / meta["name"]
        try:
            Parser(tokenize(path.read_text())).parse_program()
            passed.append(meta["name"])
        except ParseError as e:
            failed.append((meta["name"], f"{e.__class__.__name__}: {e}"))
        except Exception as e:  # noqa: BLE001 — surface any lexer/other bug
            failed.append((meta["name"], f"{e.__class__.__name__}: {e}"))

    rate = len(passed) / len(expected_imports)
    assert rate >= 0.90, (
        f"corpus parse rate {rate:.0%} below 90% target. "
        f"Passed: {len(passed)}/{len(expected_imports)}. Failures: {failed}"
    )
