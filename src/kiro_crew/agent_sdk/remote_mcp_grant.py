"""What a remote resource holder may read of a session's remote MCP server.

The agent-SDK boundary in front of the two ACP-layer reads
``mcp_gateway.resource_holder_http`` needs (rfc-mcp-resource-subscriptions §4.11):

- :func:`session_remote_element`: the session's effective MCP array element for
  one server, after project trust, the ``tools`` allowlist and switch-offs, the
  same array its engine is given;
- :func:`grant_entry`: one stored entry of the KAS MCP grant vault, value and
  revision, by name.

Only ``mcp_gateway.resource_holder_http`` imports it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional


def session_remote_element(
    agent: str, server: str, *, work_dir: str | Path | None = None
) -> Optional[dict[str, Any]]:
    """*server*'s element in the MCP array a session running as *agent* is given. Blocking.

    ``None`` when the array has no element by that name: the spec declares none,
    the project spec is untrusted, the ``tools`` allowlist leaves it out, or it is
    switched off.
    """
    from kiro_crew.acp.session_mcp import session_mcp_servers

    for element in session_mcp_servers(agent, work_dir=work_dir):
        if isinstance(element, dict) and element.get("name") == server:
            return element
    return None


def sign_in_held_apart(names: list[str]) -> bool:
    """Whether any running engine keeps these vault entries apart from the vault now.

    An engine signing in to a server afresh keeps that server's saved sign-in out
    of its own reads until the new one is saved; nothing else presents it meanwhile.
    """
    from kiro_crew.acp.kas_secret_storage import _ENGINES

    return any(engine.holds_apart(names) for engine in list(_ENGINES))


def grant_entry(name: str) -> Optional[tuple[str, str]]:
    """``(value, revision)`` of vault entry *name*, or ``None``. Blocking."""
    from kiro_crew.acp.kas_secret_storage import McpGrantStore
    from kiro_crew.config.paths import data_home

    return McpGrantStore(data_home()).get(name)


__all__ = ["grant_entry", "session_remote_element", "sign_in_held_apart"]
