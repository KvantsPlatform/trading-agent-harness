# Third-party notices

trading-agent-harness is licensed under Apache-2.0 (see [LICENSE](./LICENSE)).
It depends on the following third-party packages. This file lists the licenses
of notable direct dependencies; each package's own distribution contains its
full license text.

## nautilus_trader — LGPL-3.0-or-later

[NautilusTrader](https://github.com/nautechsystems/nautilus_trader) is licensed
under the GNU Lesser General Public License v3.0. trading-agent-harness uses
nautilus_trader **unmodified, as a dynamically-linked / separately-installed
Python package dependency** (imported at runtime via the standard Python import
mechanism). No nautilus_trader source code is vendored, copied, or modified in
this repository. Per the LGPL-3.0, you may replace the installed
nautilus_trader package with a modified version; the harness will use whichever
version is installed in your environment. The nautilus_trader source code is
available at the link above.

## ccxt — MIT

[ccxt](https://github.com/ccxt/ccxt) (unified crypto exchange API) is MIT
licensed. Used as an unmodified dependency for OHLCV / funding-rate data
fetching and venue metadata.

## Other direct dependencies

| Package | License |
| --- | --- |
| fastapi | MIT |
| uvicorn | BSD-3-Clause |
| SQLAlchemy | MIT |
| pydantic | MIT |
| pandas | BSD-3-Clause |
| numpy | BSD-3-Clause |
| scipy | BSD-3-Clause |
| exchange-calendars | Apache-2.0 |
| pyarrow | Apache-2.0 |
| duckdb | MIT |
| httpx | BSD-3-Clause |
| python-dotenv | BSD-3-Clause |
| mcp (Model Context Protocol SDK) | MIT |
| numba | BSD-2-Clause |
| pytest (dev) | MIT |

If you redistribute this software, retain this notices file alongside the
LICENSE.
