# Claude Code + trading-agent-harness

Connect Claude Code to the harness over MCP (stdio). Claude Code launches
`harness-mcp` as a local subprocess — no server to run, no port, no token.

## Setup

1. Install the harness (in a venv or with pipx):

   ```bash
   pip install trading-agent-harness
   # or, from a checkout:
   pip install -e .
   ```

2. Copy `.mcp.json` from this directory into the root of the project you want
   to work in (or merge the `trading-harness` entry into an existing
   `.mcp.json`). Claude Code auto-discovers project-scoped `.mcp.json` files.

   Alternatively register it globally:

   ```bash
   claude mcp add trading-harness -- harness-mcp
   ```

3. Start Claude Code in that project and approve the server when prompted.
   `/mcp` shows the connection status and the tool list.

## Environment

The example `.mcp.json` sets `KVANTS_FORCE_SYNTHETIC=1` so every backtest runs
against the deterministic seeded synthetic OHLCV generator — fully offline.
Remove that entry to let the harness fetch real exchange data via ccxt
(cached under `HARNESS_DATA_DIR`, default `~/.trading-agent-harness`).

Other useful variables (set them in the `env` block):

| Variable | Purpose |
|---|---|
| `HARNESS_DATA_DIR` | Writable data root (OHLCV cache, sqlite DB, brains). |
| `HARNESS_DATABASE_URL` | Override the sqlite strategy store. |
| `KVANTS_FORCE_SYNTHETIC` | `1` = never touch a real exchange. |

## A good first prompt

> Using the trading-harness MCP tools: list the node catalog and the strategy
> templates, then create a strategy from the `momentum-crossover` template,
> validate it, and run a 30-day backtest. Report net return, max drawdown,
> Sharpe, and trade count — and tell me whether you would reject it and why.

## Operating rules worth pinning in CLAUDE.md

- Validate after every graph mutation (`validate_strategy`).
- Never invent node types or params — read them from `get_node_catalog` /
  `describe_node`.
- A quick backtest only catches implementation errors; harden with
  `run_walk_forward` and `run_gates` before trusting any result.
- A gate failure is a block, not a suggestion.
- Prefer rejecting a candidate over overstating confidence.
