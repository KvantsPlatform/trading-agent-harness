# Connecting any MCP-capable agent

The harness exposes one MCP server with two transports. Both serve the same
tool surface (catalog, templates, strategy CRUD, graph mutation, validation,
backtests, walk-forward, gates, cost model, Pine import/export, brain notes,
creation-gym tools).

## 1. stdio (default — local agents)

The agent launches the server as a subprocess and speaks MCP over
stdin/stdout:

```bash
harness-mcp
```

Generic client config shape (Cursor, Windsurf, Cline, custom SDK clients all
accept an equivalent):

```json
{
  "mcpServers": {
    "trading-harness": {
      "command": "harness-mcp",
      "args": [],
      "env": { "KVANTS_FORCE_SYNTHETIC": "1" }
    }
  }
}
```

Python SDK sketch:

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

params = StdioServerParameters(command="harness-mcp")
async with stdio_client(params) as (read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool("list_templates", {})
```

## 2. Streamable HTTP (remote / shared agents)

Run the server as a service:

```bash
HARNESS_MCP_TOKEN=change-me harness-mcp --http --port 8010
```

- With `HARNESS_MCP_TOKEN` set, every request must carry
  `Authorization: Bearer <token>`.
- Without a token the server binds to `127.0.0.1` only — it will not expose
  an unauthenticated server on a public interface.

Point any streamable-HTTP MCP client at:

```text
http://127.0.0.1:8010/mcp
```

## Recommended agent loop

```text
1. get_node_catalog / list_templates — learn the vocabulary. Never invent nodes.
2. create_strategy (from template or empty), then set_graph / add_node /
   wire_nodes / set_node_param to express ONE hypothesis.
3. validate_strategy after every mutation. Fix errors before moving on.
4. run_backtest (short window) to catch implementation errors only.
5. run_walk_forward + run_gates + cost_model to harden.
6. creation_score to rank candidates; append_brain_note to record decisions.
7. Iterate within a fixed budget; report rejected candidates, not just winners.
```

## Data & determinism

- `KVANTS_FORCE_SYNTHETIC=1` forces the seeded synthetic OHLCV generator —
  offline, deterministic, ideal for CI and agent evaluation loops.
- Unset it to fetch real OHLCV through ccxt; bars are cached as parquet under
  `HARNESS_DATA_DIR` (default `~/.trading-agent-harness`).
- Strategies persist in a sqlite DB at `HARNESS_DATABASE_URL`
  (default `<HARNESS_DATA_DIR>/harness.db`), so sessions survive restarts.
