"""trading-agent-harness core library.

Keep this module import-light: no engine / pandas / sqlalchemy imports at
package init. Import submodules explicitly, e.g.::

    from harness_core.catalog import load_catalog
    from harness_core import api
"""

__version__ = "0.1.0"
