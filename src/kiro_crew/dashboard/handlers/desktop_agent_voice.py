"""The desktop agent's duplex voice session, and the provider the owner picks for it.

* ``GET /api/computer-use/desktop-agent/voice``: the WebSocket of one voice session
  (:mod:`kiro_crew.dashboard.duplex_voice`). Origin check, the desktop agent's own gate,
  Computer Use on, and a registered provider picked; else 409, and speech-to-text is used.
* ``GET .../voice-provider``: ``{"chosen", "providers"}``, one capability row per
  registered provider. Core registers none, and then nothing is drawn.
* ``PUT .../voice-provider`` ``{"provider"}``: pick one by name, or ``""`` for none. The
  only writer of the record (:mod:`kiro_crew.computer_use.desktop_agent.voice_choice`).
  Every open session ends, so a provider the owner dropped stops hearing at once.

A session also ends when Computer Use or the preview goes off, by the owner or by policy.
"""

from __future__ import annotations

import asyncio
import logging

from aiohttp import web

from kiro_crew import speech_providers
from kiro_crew.computer_use.desktop_agent import voice_choice
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard.handlers._shared import read_bounded_json
from kiro_crew.dashboard.handlers.computer_use_desktop_agent import (
    ERR_COMPUTER_USE_OFF,
    ERR_OFF,
    MAX_BODY_BYTES,
    OP_VOICE,
    OP_VOICE_PROVIDER,
    DesktopAgent,
    _audit,
    _error,
    _gate,
    _preview_admits,
    duplex_voice_picked,
)
from kiro_crew.dashboard.origin import check_origin, mark_audit_claimed
from kiro_crew.dashboard.ws_heartbeat import LagTolerantWebSocketResponse

logger = logging.getLogger(__name__)

ERR_NO_PROVIDER = "duplex_provider_missing"
ERR_BUSY_VOICE = "duplex_busy"
#: Two: the panel opens the next session before it lets the last one go.
MAX_SESSIONS = 2
MAX_FRAME_BYTES = 128 * 1024

#: How often an open session asks whether it is still allowed.
GRANT_CHECK_SECS = 2.0

#: The open sessions' end signals.
_open: set[asyncio.Event] = set()


async def api_desktop_agent_voice(request: web.Request) -> web.StreamResponse:
    """GET .../voice: one duplex voice session over a WebSocket."""
    if not check_origin(request, require=True):
        _audit(request, OP_VOICE, "denied", "origin refused")
        mark_audit_claimed(request)
        raise web.HTTPForbidden(text="WebSocket origin not allowed")
    agent, refused = await _gate(request, OP_VOICE)
    if refused is not None or agent is None:
        return refused if refused is not None else _error("not_found", 404)
    if len(_open) >= MAX_SESSIONS:
        return _error(ERR_BUSY_VOICE, 503)
    revoked = asyncio.Event()
    _open.add(revoked)
    try:
        # Read after the session can be ended, so a change made meanwhile ends it.
        if not (await asyncio.to_thread(agent.read_facts)).computer_use_on:
            return _error(ERR_COMPUTER_USE_OFF, 409)
        provider = await asyncio.to_thread(duplex_voice_picked)
        if provider is None:
            return _error(ERR_NO_PROVIDER, 409)
        from kiro_crew.dashboard.duplex_voice import run_session

        stt = (await asyncio.to_thread(KiroCrewConfig.load)).stt
        session = provider.open_session(stt)
        ws = LagTolerantWebSocketResponse(heartbeat=30, max_msg_size=MAX_FRAME_BYTES)
        await ws.prepare(request)
        _audit(request, OP_VOICE, "started")
        outcome = "error"
        watch = asyncio.ensure_future(_end_with_grants(agent, provider.name, revoked))
        try:
            outcome = await run_session(
                ws,
                session,
                ends_utterances=provider.ends_utterances is True,
                silence_ms=stt.silence_ms,
                revoked=revoked,
            )
        finally:
            watch.cancel()
            # Before the close, which can wait seconds for a page that has gone.
            _audit(request, OP_VOICE, outcome)
            await ws.close()
        return ws
    finally:
        _open.discard(revoked)


async def _end_with_grants(agent: DesktopAgent, name: str, revoked: asyncio.Event) -> None:
    """End the session once Computer Use (a policy included) or the preview is off, or the
    owner's choice is no longer the provider called *name*, which hears this one."""
    while True:
        facts = await asyncio.to_thread(agent.read_facts)
        picked = await asyncio.to_thread(duplex_voice_picked)
        if not (facts.computer_use_on and facts.preview and picked and picked.name == name):
            break
        await asyncio.sleep(GRANT_CHECK_SECS)
    revoked.set()


def end_open_sessions() -> None:
    """On the loop. The owner withdrew what an open voice session needs: end each now."""
    for revoked in _open:
        revoked.set()


async def api_voice_provider_get(request: web.Request) -> web.Response:
    """GET .../voice-provider: the providers this edition registers, and the picked one."""
    _agent, refused = await _gate(request, OP_VOICE_PROVIDER)
    if refused is not None:
        return refused
    return web.json_response(await _choice())


async def api_voice_provider_put(request: web.Request) -> web.Response:
    """PUT .../voice-provider: pick a registered provider, or none."""
    agent, refused = await _gate(request, OP_VOICE_PROVIDER)
    if refused is not None or agent is None:
        return refused if refused is not None else _error("not_found", 404)
    body, err = await read_bounded_json(request, max_bytes=MAX_BODY_BYTES)
    if err is not None or body is None:
        return err if err is not None else _error("invalid_json", 400)
    name = body.get("provider")
    if not isinstance(name, str) or (name and speech_providers.duplex_provider(name) is None):
        return _error("invalid_provider", 400)
    # Dropping a provider always works; picking one is part of the preview.
    if name and not await _preview_admits():
        _audit(request, OP_VOICE_PROVIDER, "denied", "feature preview off")
        return _error(ERR_OFF, 409)
    try:
        await asyncio.to_thread(voice_choice.choose, name)
    except OSError:
        logger.warning("could not record the duplex voice provider", exc_info=True)
        # Nothing changed, so nothing ends; an open session checks the record by itself.
        return _error("config_write_failed", 500)
    end_open_sessions()
    agent.schedule_push()
    _audit(request, OP_VOICE_PROVIDER, "ok")
    return web.json_response(await _choice())


async def _choice() -> "dict[str, object]":
    providers = speech_providers.duplex_providers()
    chosen = await asyncio.to_thread(voice_choice.chosen) if providers else ""
    stt = (await asyncio.to_thread(KiroCrewConfig.load)).stt if providers else None
    rows = await speech_providers.registered_entries(providers, lambda _provider: stt)
    return {"chosen": chosen, "providers": rows}
