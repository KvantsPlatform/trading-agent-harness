"""Strategy brain: analytic components, disk storage, operational layers, markdown brain.

Vendored from the Kvants monorepo (`backend/app/brain/`):

- ``components``  — pure pandas/numpy analytics (FullBrain, compute_full_brain).
- ``storage``     — on-disk analytic brain under ``DATA_DIR/brains/{id}/``
                    (trades.parquet, brain.json, snapshots.parquet).
- ``layers``      — Mirror / Gatekeeper / Memory operational layers.
- ``brain``       — markdown brain on the Strategy row + BrainEvent log.
- ``regime``      — regime detection (vendored by the engine slice).

Not vendored (product-only): ``contracts``, ``forecast``, ``conscious_loop``,
``facts``, ``graph_compiler`` and the heartbeat loop.

No submodule imports here on purpose — importing ``harness_core.brain`` must stay
side-effect free (``storage`` mkdirs, ``brain`` touches the DB models).
"""
