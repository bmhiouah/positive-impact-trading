"""Pytest bootstrap shared by the whole suite.

``ib_insync`` / ``eventkit`` call ``asyncio.get_event_loop()`` at import time.
On Python 3.14 that raises when the MainThread has no loop set — which is
exactly what happens during collection of modules that import ``ib_insync``
(e.g. ``tests/test_contracts.py`` → ``marketmind.broker.contracts``).

Importing ``marketmind.ib_compat`` first installs a loop so collection and
unit tests work without a manual preload.
"""

from __future__ import annotations

from marketmind import ib_compat  # noqa: F401
