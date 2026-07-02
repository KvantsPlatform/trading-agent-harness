# Contributing

Thanks for looking at the trading-agent-harness. Before writing code, read the
one structural fact that shapes what kinds of PRs can land here: a large part
of `harness_core` is a vendored snapshot of an upstream engine. Details below.

## Dev setup

```bash
git clone https://github.com/KvantsPlatform/trading-agent-harness.git
cd trading-agent-harness
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Python 3.12+ is required (`nautilus_trader` needs it). All dependencies,
including dev tools (`pytest`), come from `pyproject.toml`.

You can also run everything from the checkout without installing:

```bash
PYTHONPATH=. python -m harness_cli.main catalog list
```

## Running the tests

```bash
pytest
```

As of v0.1.0 this is `232 passed` in under a minute. The suite is fully
self-contained: `tests/conftest.py` redirects `HARNESS_DATA_DIR` and
`HARNESS_DATABASE_URL` into a session temp directory and defaults
`KVANTS_FORCE_SYNTHETIC=1`, so tests never touch the network or your
`~/.trading-agent-harness`. A `slow` marker exists for long-running cases
(`pytest -m "not slow"` skips them).

Every PR should run the suite; add tests alongside behavior changes. Tests for
bug reproductions are the single most useful contribution — see below for why.

## The vendored-code policy

This repository is a standalone extraction of the trading harness inside
[Kvants Studio](https://kvants.ai). The split matters for where fixes go:

- **Vendored (upstream-owned):** the strategy engine and its surroundings —
  `harness_core/engine/`, `harness_core/compiler/`, `harness_core/exporters/`,
  `harness_core/pine_parser/`, `harness_core/pine_importer/`,
  `harness_core/data_service/`, `harness_core/exchanges/`,
  `harness_core/brain/`, `harness_core/signal_logger/`, and the node-catalog
  data. Fixes to these land in Kvants Studio first and are then re-synced into
  this repo (the rewrite is mechanical, so snapshots stay faithful). A fix
  applied only here would be silently overwritten by the next sync.
- **Harness-native (owned here):** `harness_cli/`, `harness_mcp/`,
  `harness_api/`, `harness_core/config.py`, `harness_core/api.py`,
  `harness_core/models.py`, `harness_core/catalog/` (the loader, not the
  data), packaging (`pyproject.toml`, `Dockerfile`, `docker-compose.yml`),
  `tests/`, `docs/`, `examples/`, and `knowledge/`.

Practically:

- Found a bug in backtest math, the compiler, gates, or a node's semantics?
  **Open an issue with a reproduction** — a graph (or recipe) JSON, the exact
  command, expected vs. actual output. Attach a failing test if you can; the
  fix gets made upstream and re-synced, and your test stays here as the
  regression guard.
- Found a bug in the CLI, MCP server, HTTP API, packaging, docs, or examples?
  **Open a PR directly.**

## PRs that are welcome

- Documentation fixes and clarifications.
- New example recipes, example graphs, and agent-integration examples under
  `examples/`.
- Tests — especially reproductions of engine bugs and coverage of the CLI/MCP
  surfaces.
- CLI / MCP / API ergonomics: better error messages, missing flags, exit-code
  correctness.
- Packaging and install fixes. (Known open item: the Docker image build fails
  on arm64 hosts in v0.1.0 because the `pyarrow<19` pin forces pip onto a
  `nautilus_trader` version with no linux-arm64 wheel — see
  [docs/getting-started.md](docs/getting-started.md#docker-compose).)

## Open an issue first for

- Engine, gate, or scoring semantics changes (upstream-owned; see above).
- New node types — the catalog is upstream-owned, and every node addition has
  compiler, validator, backtest, and Pine-export consequences.
- Wiring real data providers into the intentional stubs (stock data,
  market-state fetchers, the learning scheduler). These are stubbed by design
  in this release, not forgotten.
- Anything related to live trading. v0.1.0 contains no live execution and
  that is deliberate; the venue-credential plumbing that exists is inert.

Two lines we hold regardless of PR quality: defaults stay skeptical (no PRs
that loosen default gate thresholds or make the synthetic-data fallback
quieter), and honesty beats convenience (a change that makes weak strategies
look better will be rejected even if users would like it).

## Code style

There is no enforced formatter or linter config in this repo. Match the
surrounding code, and keep two hard conventions:

- **Import-light entry points.** `harness --help` must stay fast; heavy
  imports (engine, pandas, SQLAlchemy, nautilus) belong inside command
  handlers, not at module top. The existing modules show the pattern.
- **CLI contract stability.** The CLI prints JSON to stdout, errors to stderr,
  and uses exit codes 0 (success/pass), 1 (invalid/not found/gate fail),
  2 (bad arguments/missing input), 3 (backend unreachable). Agents script
  against this; don't break it.

## Licensing

Contributions are accepted under the repository's Apache-2.0 license. One
boundary to respect: `nautilus_trader` is LGPL-3.0 and is used strictly as an
unmodified, separately-installed dependency — do not vendor or copy its source
into this repo (see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
