"""The Owner reads of one Bot's MCP servers: ``/v1/crew/owner/bots/{slug}/mcp-servers``.

They read the servers in the Bot's own agent file through the service behind the Bot's
Capabilities page (``GET /api/agents/{name}/capabilities``). Only the servers the file adds
to the worker's own are listed. Nothing here writes the file.

Who may call: the machine owner alone (``crew_api_owner_bot_config._bot_twin``). A server's
definition says what program this machine runs, so an app, a teammate, the entry port and
an internal caller are refused.

No answer, error or log line holds the value of an environment variable or a header. A
read says whether each one is set, and where its value is kept.
"""

from __future__ import annotations

import asyncio
import logging
import stat
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Final

from aiohttp import web

from kiro_crew.agent_capabilities import (
    CapabilityError,
    _rows,
    safe_view,
)
from kiro_crew.dashboard.crew_api_owner import Handler
from kiro_crew.dashboard.crew_api_owner_bot_config import (
    _bot_twin,
    _error,
)
from kiro_crew.platform import redact_via_context

logger = logging.getLogger(__name__)

LIST_OPERATION: Final = "crew_api.owner_bots.mcp_servers.list"
READ_OPERATION: Final = "crew_api.owner_bots.mcp_servers.read"

#: What a read shows in place of an argument or a URL that holds a credential.
MASK: Final = "[REDACTED]"

#: Each 503's text names the file the read could not use, and nothing more.
_UNREAD_BOT_FILE: Final = "the Bot's agent file could not be read"
_UNREAD_WORKER_FILE: Final = (
    "the agent file every Bot's workers share could not be read; the Bot's own file is not at fault"
)
_UNREAD_OTHER: Final = "the Bot's MCP servers could not be read"


class _Refused(Exception):
    """A refusal of the request, with the contract's code. Never carries a value."""

    def __init__(self, status: int, code: str, message: str, param: str | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.message, self.param = status, code, message, param


def _require_approval_lists(spec: Mapping[str, Any]) -> None:
    """Refuse a file whose server holds ``autoApprove`` as anything but a list of names.

    The shared reader walks a string letter by letter, so ``"read"`` would read as four
    approvals. It answers ``invalid_spec`` for a list that holds anything but a name, so a
    value that is not a list gets that code too.
    """
    servers = spec.get("mcpServers")
    for entry in servers.values() if isinstance(servers, dict) else ():
        approved = entry.get("autoApprove", []) if isinstance(entry, dict) else []
        if not isinstance(approved, list) or not all(isinstance(t, str) for t in approved):
            raise CapabilityError("invalid_spec")


def _bound_to_a_link(bot: str) -> bool:
    """Whether *bot* is bound to its own file and a link, broken or not, stands at its name.

    That is a file the owner must fix, not a Bot without one. The link is looked at,
    never followed.
    """
    from kiro_crew import platform_compat
    from kiro_crew.config.loader import KiroCrewConfig
    from kiro_crew.mate_config import mate_config_path

    try:
        binding = KiroCrewConfig.load().agents.get(bot)
    except Exception:
        return False
    if binding is None or getattr(binding, "kiro_agent", "") != bot:
        return False
    found = platform_compat.stat_unless_absent(mate_config_path(bot), follow_symlinks=False)
    return found is not None and stat.S_ISLNK(found.st_mode)


class _File:
    """One read of a Bot's agent file: its spec, revision, rows and own servers. Blocking."""

    def __init__(self, bot: str) -> None:
        from kiro_crew import mate_capabilities
        from kiro_crew.agent_sdk import agent_specs
        from kiro_crew.config.paths import mate_agents_dir
        from kiro_crew.mate_worker import (
            MATE_WORKER_AGENT,
            _use_registered_app_launch_lines,
            worker_additions,
        )

        # Looked at before ``binding_is_mate``, whose ``is_file()`` follows the link.
        try:
            linked = _bound_to_a_link(bot)
        except OSError:
            raise _Refused(503, "capabilities_unavailable", _UNREAD_BOT_FILE) from None
        if linked:
            raise CapabilityError("invalid_spec")
        if not mate_capabilities.binding_is_mate(bot):
            raise _Refused(
                409,
                "bot_file_required",
                "this Bot shares an agent template and has no agent file of its own to hold servers",
            )
        unread: list[Any] = []
        try:
            _path, self.spec = mate_capabilities._load_spec(bot, unread=unread)
        except CapabilityError:
            if unread:
                # The disk failed the read; the file itself was not refused.
                raise _Refused(503, "capabilities_unavailable", _UNREAD_BOT_FILE) from None
            raise
        _require_approval_lists(self.spec)
        self.revision = mate_capabilities._revision(self.spec)
        self.rows = _rows(self.spec, {})
        try:
            base = agent_specs.load_agent_spec(mate_agents_dir(), MATE_WORKER_AGENT)
        except agent_specs.AgentSpecUnreadable:
            raise _Refused(503, "capabilities_unavailable", _UNREAD_WORKER_FILE) from None
        #: The servers the worker merge takes from the Bot's file, decided by the merge itself.
        added = worker_additions(base, self.spec)["mcpServers"]
        self.servers: dict[str, dict[str, Any]] = {
            name: entry for name, entry in self.rows["mcpServers"].items() if name in added
        }
        # An app's server starts as the app registers it now, whatever the file says.
        written = dict(self.servers)
        _use_registered_app_launch_lines(base, {"mcpServers": self.servers})
        #: The servers whose launch line is the app's registration, not the file's.
        self.from_app = {n for n, e in self.servers.items() if e is not written[n]}


# ── what a read shows ────────────────────────────────────────────────────────


def _values_view(values: Any, *, vault: bool, from_app: bool) -> dict[str, Any]:
    """Each name of an env or header map with whether it is set and where it is kept.

    A value the vault does not hold is kept where the launch line came from: the Bot's
    file, or the app's registration when the app's server is started as the app
    registers it, so editing the file would not change it.
    """
    from kiro_crew.mcp_gateway.secret_uri import secret_reference_keys

    values = values if isinstance(values, dict) else {}
    referenced = set(secret_reference_keys(values)) if vault else set()
    return {
        redact_via_context(name): {
            "set": bool(value),
            "stored_in": (
                "vault" if name in referenced else "app_registration" if from_app else "agent_file"
            ),
        }
        for name, value in values.items()
    }


def _view(name: str, entry: dict[str, Any], revision: str, *, from_app: bool) -> dict[str, Any]:
    from kiro_crew.mcp_cleanup import mcp_entry_is_muted

    shown = safe_view(entry)
    view: dict[str, Any] = {"object": "crew.bot_mcp_server", "name": name, "revision": revision}
    if (kind := _kind(entry)) == "url":
        view["url"] = shown.get("url") or ""
        view["headers"] = _values_view(entry.get("headers"), vault=False, from_app=from_app)
    elif kind == "command":
        view["command"] = shown["command"]
        view["args"] = shown.get("args") or []
        view["env"] = _values_view(entry.get("env"), vault=True, from_app=from_app)
    # No route here tries a server, so none can say that one works.
    view["status"] = {"state": "disabled" if mcp_entry_is_muted(entry) else "not_checked"}
    return view


def _kind(entry: Mapping[str, Any]) -> str:
    """What says what *entry* starts or reaches: ``registry``, ``url``, ``command`` or nothing.

    A ``type: registry`` entry follows the organization's catalog, whatever command or URL
    stands beside it.
    """
    from kiro_crew.mcp_cleanup import mcp_entry_is_registry_governed, mcp_entry_is_remote

    if mcp_entry_is_registry_governed(entry):
        return "registry"
    return "url" if mcp_entry_is_remote(entry) else "command" if entry.get("command") else ""


#: One route's own work, run for the Bot the path names: (request, the Bot's config name).
Step = Callable[[web.Request, str], Awaitable[web.StreamResponse]]


def _route(step: Step, operation: str) -> Callable[[Handler], Handler]:
    """The builder of *step*'s Owner route, whose failures are answered without their text."""

    async def _run(request: web.Request, _twin: Handler, bot: str, _cfg: Any) -> web.StreamResponse:
        refused: _Refused
        try:
            return await step(request, bot)
        except CapabilityError:
            # The protected read refused the file, or the file is not an agent.
            refused = _Refused(
                409, "invalid_spec", "the Bot's agent file is not a valid agent; correct it first"
            )
        except _Refused as exc:
            refused = exc
        except (OSError, ValueError) as exc:
            # The error can quote the file, so only its type is logged.
            logger.warning("Bot MCP servers: %s failed: %s", operation, type(exc).__name__)
            refused = _Refused(503, "capabilities_unavailable", _UNREAD_OTHER)
        return _error(request, refused.status, refused.code, refused.message, refused.param)

    return lambda twin: _bot_twin(twin, operation, _run)


def _found(file: _File, name: str) -> dict[str, Any]:
    if name not in file.servers:
        raise _Refused(404, "not_found", "this Bot has no MCP server of its own by that name")
    return file.servers[name]


async def _list(request: web.Request, bot: str) -> web.Response:
    file = await asyncio.to_thread(_File, bot)
    data = [
        _view(n, e, file.revision, from_app=n in file.from_app) for n, e in file.servers.items()
    ]
    return web.json_response({"object": "list", "revision": file.revision, "data": data})


async def _read(request: web.Request, bot: str) -> web.Response:
    name = request.match_info["server"]
    file = await asyncio.to_thread(_File, bot)
    entry = _found(file, name)
    return web.json_response(_view(name, entry, file.revision, from_app=name in file.from_app))


#: Each route's builder, given the handler of the Capabilities page's route.
list_route = _route(_list, LIST_OPERATION)
read_route = _route(_read, READ_OPERATION)
