"""``GET /v1/crew/owner/bots/{slug}/health``: whether one Bot's own chat is moving.

The answer says whether a turn runs in the Bot's chat, the state of its engine process
and how many messages wait. For a running turn it also says when the turn started, when
something last happened in it, what it waits for and whether it is stalled.

``idle`` is said only when no turn runs and no Kiro Crew sub-agent of the chat runs, waits
to start or still delivers its result: that is asked the way the dashboard's Reload
asks it (``subagents_attached_async``, which counts what it cannot read as attached). With
one there, a workflow of the chat that has not ended, or either one that cannot be ruled
out, ``status`` is ``unknown``. The engine's own
background sub-agents are not asked: a read of them is a follow-up.

The verdict is the dashboard's own: ``session_health.SessionHealthMonitor`` classifies the
same snapshot ``GET /api/sessions/health`` is made from, with its threshold
(``STALL_AFTER_SECS``). Nothing here decides on its own that a turn is stuck. The log scan
that route adds as a second source is left out: it names log lines, not states.

"When something last happened" needs a look at the turn from time to time, because the
monitor remembers when a turn's progress marks last moved only from one look to the next.
A gateway with no dashboard open has no timer that looks, so :func:`watch` starts one with
each turn of a Bot's chat, and it ends with the turn. No timer runs while no Bot turn does.

No event tells a change: a client reads this route when it wants to know.

Who may call: the machine owner alone, as on the other owner Bot routes.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import TYPE_CHECKING, Any, Final

from aiohttp import web

from kiro_crew.dashboard import session_health
from kiro_crew.dashboard.crew_api_grant_requests import _host_owner_refusal
from kiro_crew.dashboard.crew_api_owner import Handler, owner_route
from kiro_crew.dashboard.crew_api_owner_bot_config import _resolve_bot, audit_gated

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

OPERATION: Final = "crew_api.owner_bots.health"

#: How often a running Bot turn is looked at.
SAMPLE_SECS: Final = 5.0

IDLE: Final = "idle"
RUNNING: Final = "running"
UNKNOWN: Final = "unknown"
NONE: Final = "none"

APPROVAL: Final = "approval"
QUESTION: Final = "question"
WORKERS: Final = "workers"
TIMER: Final = "timer"
RATE_LIMIT: Final = "rate_limit"
RETRY: Final = "retry"
ENGINE: Final = "engine"
#: Everything ``waiting_for`` can say.
WAITS: Final = (NONE, APPROVAL, QUESTION, WORKERS, TIMER, RATE_LIMIT, RETRY, ENGINE)

_WAIT_OF: Final = {
    session_health.HEALTH_WAITING_PERMISSION: APPROVAL,
    session_health.HEALTH_WAITING_INPUT: QUESTION,
    session_health.HEALTH_WAITING_CHILDREN: WORKERS,
    session_health.HEALTH_WAITING_DEPENDENCY: TIMER,
}

#: The verdicts' memory of when each Bot chat last moved. Its own monitor: the
#: dashboard's forgets a chat its own snapshot leaves out.
_MONITOR = session_health.SessionHealthMonitor(include_log_scan=False)
_WATCHES: weakref.WeakKeyDictionary[Any, asyncio.Task[None]] = weakref.WeakKeyDictionary()


async def _engine_state(state: DashboardState, slot: _ChatSlot) -> str:
    """``running``, ``stopped`` (the process is dead), ``starting``, ``not_started``, or
    ``unknown`` when the engine cannot be asked."""
    from kiro_crew.dashboard.chat_handlers import _cancel_target

    key = _cancel_target(slot)
    try:
        alive = await state.sessions.is_provider_alive(key)
    except Exception:  # noqa: BLE001 - what cannot be read is not said to have stopped
        logger.warning("Bot health: the engine of %s cannot be asked", key, exc_info=True)
        return UNKNOWN
    if alive is None:
        return "starting" if state.sessions.start_in_flight(key) else "not_started"
    return "running" if alive else "stopped"


#: Per chat, the retry notice last seen newest and the engine's event count then.
_NOTICE_SEEN: weakref.WeakKeyDictionary[Any, tuple[int, int | None]] = weakref.WeakKeyDictionary()


def _engine_events(slot: _ChatSlot) -> int | None:
    """How many events the engine has sent for this prompt, thinking included."""
    client = getattr(slot, "_acp_client", None)
    handle = getattr(client, "_handle", None) or client
    count = getattr(getattr(handle, "last_prompt_stats", None), "event_count", None)
    return count if isinstance(count, int) else None


def _quiet_since(slot: _ChatSlot, row: dict[str, Any]) -> bool:
    """Whether the engine has sent nothing since *row*, the newest, was first seen.
    Thinking writes no row, so the engine's own event count tells."""
    count = _engine_events(slot)
    seen = _NOTICE_SEEN.get(slot)
    if seen is None or seen[0] != id(row):
        _NOTICE_SEEN[slot] = (id(row), count)
        return True
    return seen[1] == count


def _gateway_retry(slot: _ChatSlot, recovering: bool) -> str | None:
    """``rate_limit`` or ``retry`` while the gateway's own retry of a failed request is
    pending: its notice, sent before the turn's first output or after it, is still the
    newest row (the replay's own rows aside) and the engine has sent nothing since; or,
    while the monitor calls the turn *recovering*, the engine has not answered the
    re-send."""
    from kiro_crew.dashboard import chat_utils as cu
    from kiro_crew.dashboard.state import _TURN_CONTINUING_INJECT_KINDS

    throttled = {cu.TRANSIENT_NOTICE_THROTTLE_RETRYING, cu.TRANSIENT_NOTICE_THROTTLE_RESUMING}
    pending = throttled | {cu.TRANSIENT_NOTICE_RETRYING, cu.TRANSIENT_NOTICE_RESUMING}
    newest: dict[str, Any] | None = None
    notice = None
    for row in reversed(slot.messages[-20:]):
        meta = row.get("meta") or {}
        if row.get("role") == "inject" and meta.get("injectKind") in _TURN_CONTINUING_INJECT_KINDS:
            continue
        newest = row if newest is None else newest
        notice = meta.get(cu.TRANSIENT_NOTICE_META_KEY) if row.get("role") == "error" else None
        if notice is not None:
            break
    waits = notice in pending and newest is row and _quiet_since(slot, row)
    if not waits and not (recovering and _engine_silent(slot)):
        return None
    return RATE_LIMIT if notice in throttled else RETRY


def _engine_retry(slot: _ChatSlot) -> str | None:
    """``rate_limit`` or ``retry`` while the engine itself retries a failed request, else
    None: the engine's retry notice is the chat's last row and the engine has sent
    nothing since, thinking included."""
    from kiro_crew.dashboard import gateway_notice as gn

    rows = slot.messages[-1:]
    meta = (rows[0].get("meta") or {}) if rows and rows[0].get("role") == "notice" else {}
    if meta.get(gn.GATEWAY_NOTICE_META_KEY) != gn.GATEWAY_NOTICE_HARNESS_API_RETRY:
        return None
    if not _quiet_since(slot, rows[0]):
        return None
    args = meta.get(gn.GATEWAY_NOTICE_ARGS_KEY) or {}
    throttled = args.get("reason") == "rate_limit" or args.get("status") == 429
    return RATE_LIMIT if throttled else RETRY


def _engine_silent(slot: _ChatSlot) -> bool:
    """Whether the turn has no word from its engine yet: it is starting, or was asked
    and has sent nothing back."""
    client = getattr(slot, "_acp_client", None)
    if client is None:
        return True
    handle = getattr(client, "_handle", None) or client
    if hasattr(handle, "first_event_due_since"):  # a session handle (kiro-cli, KAS, codex)
        return isinstance(handle.first_event_due_since, (int, float))
    # A per-session AcpClient (Claude Code by default): its engine is not up yet, or
    # nothing came back since this prompt's stats were reset.
    # shortcut: the count of the turn before is read until this prompt is written,
    # a moment once the engine is up; upgrade to a marker on AcpClient if that shows.
    if not getattr(client, "_spawned", False):
        return True
    count = getattr(getattr(client, "last_prompt_stats", None), "event_count", None)
    return isinstance(count, int) and count == 0


def _turn(state: DashboardState, slot: _ChatSlot) -> dict[str, Any] | None:
    """The running turn's fields, or ``None`` when no turn runs. On the loop."""
    from kiro_crew.dashboard.chat_utils_slots import session_key_for

    children = session_health._children_by_parent(state.subagents) if state.subagents else {}
    session_key = session_key_for(slot.key, getattr(slot, "linked_session_key", "") or "")
    mono_now = time.monotonic()
    snap = session_health.snapshot_slot(
        slot, children_running=children.get(session_key, 0), mono_now=mono_now
    )
    # An idle chat is classified too: that is how the monitor forgets the ended turn.
    health = _MONITOR.classify_slot(snap, mono_now=mono_now)
    if health is None or not slot.turn_running:
        return None
    kind = health.classification
    if kind in _WAIT_OF:
        waiting_for = _WAIT_OF[kind]
    elif gateway_retry := _gateway_retry(slot, kind == session_health.HEALTH_RECOVERING):
        waiting_for = gateway_retry
    elif engine_retry := _engine_retry(slot):
        waiting_for = engine_retry
    elif _engine_silent(slot):
        waiting_for = ENGINE
    else:
        waiting_for = NONE
    wall_now = time.time()
    started = slot.turn_started_wall() or wall_now
    return {
        "started_at": int(started),
        "last_activity_at": int(max(started, wall_now - health.age_secs)),
        "waiting_for": waiting_for,
        "stalled": kind == session_health.HEALTH_STALLED,
    }


async def _children(state: DashboardState, slot: _ChatSlot | None, session: str) -> bool:
    """Whether a Kiro Crew sub-agent or workflow of *session* runs, waits or delivers, or
    cannot be ruled out: the dashboard Reload's own question, the sub-agent half of
    ``background_wake_absent``, and the workflow registry.
    On the loop."""
    from kiro_crew.dashboard.chat_utils_completion import (
        _slot_holds_delivery,
        subagents_attached_async,
    )

    try:
        if await subagents_attached_async(state, slot, session, OPERATION):
            return True
        # The rest of what ``background_wake_absent`` counts as sub-agent work: a run
        # in its dispatch window, tearing down or watched for a follow-up; a result
        # queued for the chat or a report a Stop set aside; the synthesis they arm.
        pending_for = getattr(state.subagents, "has_in_memory_pending_work_for", None)
        if callable(pending_for) and pending_for(session) is not False:
            return True
        current_for = getattr(state.subagents, "has_current_execution_for", None)
        if callable(current_for) and current_for(session) is True:
            return True
        if slot is not None and (
            _slot_holds_delivery(slot)
            or getattr(slot, "_held_reports", None)
            or getattr(slot, "_pending_synthesis", None)
        ):
            return True
        # Its runs are not read back yet, or that failed: a workflow cannot be ruled out.
        service = state.workflow_service
        return service is None or service.registry.has_pending_work_for(session)
    except Exception:  # noqa: BLE001 - what cannot be read may be there
        logger.warning("Bot health: the sub-agents of %s cannot be read", session, exc_info=True)
        return True


def _words(turn: dict[str, Any] | None, children: bool = False) -> tuple[str, str, bool]:
    if turn is None:
        return UNKNOWN if children else IDLE, NONE, False
    return RUNNING, turn["waiting_for"], turn["stalled"]


# ── the timer ────────────────────────────────────────────────────────


def watch(state: DashboardState, slot: _ChatSlot) -> None:
    """Look at *slot*'s turn until it ends, when *slot* is a Bot's own chat. Called as a
    turn starts, before its engine does. On the loop; never raises."""
    try:
        from kiro_crew.members import DM_SLOT_MODE

        if slot.mode != DM_SLOT_MODE or not slot.agent:
            return
        running = _WATCHES.get(slot)
        if running is not None and not running.done():
            return
        task = asyncio.get_running_loop().create_task(_watch(state, slot, slot.agent))
        _WATCHES[slot] = task
        state._background_tasks.add(task)
        task.add_done_callback(state._background_tasks.discard)
    except Exception as exc:  # noqa: BLE001 - the turn never fails for it
        logger.warning("Bot health watch not started: %s", type(exc).__name__)


async def _watch(state: DashboardState, slot: _ChatSlot, bot: str) -> None:
    """Look at the turn every :data:`SAMPLE_SECS` until it ends, so the monitor sees when
    it last moved."""
    while True:
        try:
            turn = _turn(state, slot)
        except Exception as exc:  # noqa: BLE001 - a look that fails is tried again
            logger.warning("Bot health of %s not read: %s", bot, type(exc).__name__)
            turn = None
        if turn is None and not slot.turn_running:
            return
        await asyncio.sleep(SAMPLE_SECS)


# ── the route ────────────────────────────────────────────────────────────────


async def _health(request: web.Request) -> web.StreamResponse:
    from kiro_crew import members
    from kiro_crew.dashboard.chat_handlers import _cancel_target
    from kiro_crew.dashboard.chat_utils_slots import session_key_for

    denied = await _host_owner_refusal(request, OPERATION)
    if denied is not None:
        return denied
    resolved = await _resolve_bot(request)
    if isinstance(resolved, web.Response):
        return resolved
    name, cfg = resolved
    state: DashboardState = request.app["state"]
    key = await asyncio.to_thread(_bot_thread, members.member_slug(name, cfg), name)
    slot = state._slots.get(key) if key else None
    # Known to be open but not built yet (the restore after a restart has not reached
    # it, or deferred it): what it holds cannot be read.
    # Before startup has found every chat, a bound chat with no slot may still be on
    # its way back: the restore that ``slot_exists`` reports may not have begun yet.
    unread = key is None or (
        slot is None
        and bool(key)
        and (state.slot_exists(key) or bool(getattr(state, "slot_list_rebuilding", False)))
    )
    if unread:
        engine = UNKNOWN
    else:
        engine = "not_started" if slot is None else await _engine_state(state, slot)
    # A chat that is not open can still have sub-agents.
    if slot is not None:
        session = _cancel_target(slot)
    else:
        session = session_key_for(key, "") if key else ""
    children = bool(session) and not unread and await _children(state, slot, session)
    # Last, with no await before the answer: the turn and the queue are of one moment.
    turn = _turn(state, slot) if slot is not None else None
    if unread:
        status: str = UNKNOWN
    else:
        status = _words(turn, children)[0]
    return web.json_response(
        {
            "object": "bot.health",
            "bot": name,
            "status": status,
            "engine": engine,
            "queued": None if unread else (0 if slot is None else len(slot._queue)),
            "stall_after_seconds": int(_MONITOR.stall_after_secs),
            "turn": turn,
        }
    )


def _bot_thread(slug: str, name: str) -> str | None:
    """*name*'s DM thread key, ``""`` when it has none, None when that cannot be read.

    Blocks. A binding file that is there but does not read as a binding is a thread
    this read cannot see, not proof the Bot has none.
    """
    from kiro_crew import members

    try:
        path = members.dm_binding_path(slug)
        try:
            path.stat()
        except FileNotFoundError:
            return ""
        binding = members.read_dm_binding(slug)
    except Exception:  # noqa: BLE001 - what cannot be read may be there
        logger.warning("Bot health: the thread of %s cannot be read", name, exc_info=True)
        return None
    if not binding:
        return None
    # One read decides. Bound to another name: the Bot has no thread of its own.
    if binding.get("member") != name:
        return ""
    return str(binding.get("slot_key", "") or "")


def health_route() -> Handler:
    """``GET /v1/crew/owner/bots/{slug}/health``, for the machine owner alone."""
    return audit_gated(owner_route(_health, OPERATION), _health)
