"""Per-test reset of the remote resource holder's link registry.

``kiro_crew.mcp_gateway.resource_holder_http._LINKS`` maps a (url, sign-in) to the
one live link every holder on it shares. A link left by one test holds a task of
that test's loop, so each test starts and ends with the registry empty.

Part of ``test/conftest.py``, which imports and re-binds these names so pytest
registers each fixture as the suite conftest's own. Plain module, never collected.
"""

from __future__ import annotations

import sys

from conftest_guards import per_test_guard


@per_test_guard
def _fresh_remote_holder_links():
    """No remote link outlives the test that opened it."""

    def clear():
        module = sys.modules.get("kiro_crew.mcp_gateway.resource_holder_http")
        links = getattr(module, "_LINKS", None)
        if links is not None:
            links.clear()

    clear()
    try:
        yield
    finally:
        clear()
