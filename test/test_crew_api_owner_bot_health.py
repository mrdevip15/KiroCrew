"""``GET /v1/crew/owner/bots/{slug}/health``.

Each row of the health state table over a real chat slot: what the read says, that the
stalled verdict is the dashboard's own, that only the owner reads it,
and that nothing looks at a chat while no turn runs in it.
"""

from __future__ import annotations

import functools
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from guide_route_helpers import run_guide_app
from member_goals_helpers import ORDINARY, _seed, _slug

from kiro_crew import members as members_mod
from kiro_crew.acp import raw_sdk_tasks
from kiro_crew.dashboard import crew_api_owner_bot_health as health
from kiro_crew.dashboard import routes as routes_pkg
from kiro_crew.dashboard import session_health
from kiro_crew.dashboard.chat_utils import (
    TRANSIENT_NOTICE_META_KEY,
    TRANSIENT_NOTICE_RETRYING,
    TRANSIENT_NOTICE_THROTTLE_RETRYING,
)
from kiro_crew.dashboard.state import _ChatSlot
from kiro_crew.dashboard.state_parts import slot_directory
from kiro_crew.testing.wait import async_wait_until, await_until
from kiro_crew.workflows.registry import RunRegistry

PATH = "/v1/crew/owner/bots/{slug}/health"
KEY = members_mod.DM_SLOT_KEY_PREFIX + "scout"


class _Turn:
    """A turn's task that has not ended."""

    def done(self) -> bool:
        return False


def _alive(answer: bool | None | Exception) -> Any:
    """``is_provider_alive`` of a session manager; ``None`` when there is no session."""
    return AsyncMock(side_effect=[answer])


@pytest.fixture
def chat(monkeypatch) -> SimpleNamespace:
    monkeypatch.setattr(
        health, "_MONITOR", session_health.SessionHealthMonitor(include_log_scan=False)
    )
    slot = _ChatSlot(KEY)
    slot.mode, slot.agent = members_mod.DM_SLOT_MODE, ORDINARY
    sessions = SimpleNamespace(
        is_provider_alive=_alive(True),
        start_in_flight=lambda _key: False,
        get_provider=lambda _key: None,
    )
    state = SimpleNamespace(
        owner_id="",
        _slots={KEY: slot},
        sessions=sessions,
        subagents=None,
        workflow_service=SimpleNamespace(registry=RunRegistry()),
        _background_tasks=set(),
        unrestored_slot_keys=set(),
        restoring_open_slots=False,
        slot_list_rebuilding=False,
    )
    state.slot_exists = functools.partial(slot_directory.slot_exists, state)
    return SimpleNamespace(slot=slot, state=state)


def _run(slot: _ChatSlot, *, answered: bool = True) -> None:
    """Put a running turn on *slot*, whose engine has answered unless told otherwise."""
    slot.task = _Turn()  # type: ignore[assignment]
    handle = SimpleNamespace(
        first_event_due_since=None if answered else 12.0, is_turn_active=True, _ingress_seq=1
    )
    slot._acp_client = SimpleNamespace(_handle=handle)


def _waiting_for(chat) -> str:
    turn = health._turn(chat.state, chat.slot)
    assert turn is not None and turn["stalled"] is False
    return turn["waiting_for"]


# ── the state table ──────────────────────────────────────────────────────────


def test_an_idle_chat_has_no_turn(chat) -> None:
    assert health._turn(chat.state, chat.slot) is None


def test_a_turn_that_moves_waits_for_nothing(chat) -> None:
    _run(chat.slot)
    assert _waiting_for(chat) == "none"


def test_an_open_approval(chat) -> None:
    _run(chat.slot)
    chat.slot._approval_futures["r"] = SimpleNamespace(done=lambda: False)  # type: ignore[assignment]
    assert _waiting_for(chat) == "approval"


def test_a_question(chat) -> None:
    _run(chat.slot)
    chat.slot._question_pending = True
    assert _waiting_for(chat) == "question"


@pytest.mark.parametrize(
    ("notice", "said"),
    [(TRANSIENT_NOTICE_THROTTLE_RETRYING, "rate_limit"), (TRANSIENT_NOTICE_RETRYING, "retry")],
)
def test_a_retry_says_whether_a_rate_limit_caused_it(chat, notice, said) -> None:
    _run(chat.slot)
    chat.slot._transient_5xx_retries = 1
    chat.slot.append("error", "retrying", "msg msg-err", meta={TRANSIENT_NOTICE_META_KEY: notice})
    assert _waiting_for(chat) == said


@pytest.mark.parametrize(
    ("reason", "status", "said"),
    [("rate_limit", 429, "rate_limit"), ("", 429, "rate_limit"), ("server_error", 500, "retry")],
)
def test_the_engines_own_retry_is_a_wait_until_something_follows(chat, reason, status, said):
    from kiro_crew.dashboard.harness_notice_rows import notice_row

    _run(chat.slot, answered=False)
    content, meta = notice_row(
        raw_sdk_tasks.RetryNotice(attempt=1, max_retries=10, reason=reason, status=status)
    )
    stats = chat.slot._acp_client._handle.last_prompt_stats = SimpleNamespace(event_count=3)
    chat.slot.append("notice", content, "msg msg-info", meta=meta)
    assert _waiting_for(chat) == said
    assert _waiting_for(chat) == said  # nothing came since
    stats.event_count += 1  # the model thinks: an event, no row
    assert _waiting_for(chat) == "engine"
    chat.slot.append("assistant", "back", "msg msg-a")
    assert _waiting_for(chat) == "engine"


@pytest.mark.parametrize(
    ("notice", "said"),
    [("throttle_retrying", "rate_limit"), ("retrying", "retry")],
)
def test_the_gateways_retry_is_a_wait_until_the_turn_runs_again(chat, notice, said):
    from kiro_crew.dashboard import chat_utils

    _run(chat.slot)
    chat.slot._transient_5xx_retries = 1  # stays raised until the turn ends
    value = getattr(chat_utils, f"TRANSIENT_NOTICE_{notice.upper()}")
    chat.slot.append(
        "error", "retrying", "msg msg-err", meta={chat_utils.TRANSIENT_NOTICE_META_KEY: value}
    )
    chat.slot.append("inject", "again", "msg", meta={"injectKind": "user_replay"})
    stats = chat.slot._acp_client._handle.last_prompt_stats = SimpleNamespace(event_count=1)
    assert _waiting_for(chat) == said
    assert _waiting_for(chat) == said  # nothing came since
    stats.event_count += 1  # the re-send is answered with thinking: an event, no row
    assert _waiting_for(chat) == "none"
    chat.slot.append("assistant", "back", "msg msg-a")
    assert _waiting_for(chat) == "none"
    _run(chat.slot, answered=False)  # the next re-send is out, not answered yet
    assert _waiting_for(chat) == said


@pytest.mark.parametrize(
    ("notice", "said"),
    [("throttle_resuming", "rate_limit"), ("resuming", "retry")],
)
def test_a_retry_after_the_turn_had_output_is_a_wait_too(chat, notice, said):
    from kiro_crew.dashboard import chat_utils

    _run(chat.slot)
    chat.slot.append("assistant", "half an answer", "msg msg-a")
    value = getattr(chat_utils, f"TRANSIENT_NOTICE_{notice.upper()}")
    # No retry counter: this path resumes the turn without raising it.
    chat.slot.append(
        "error", "resuming", "msg msg-err", meta={chat_utils.TRANSIENT_NOTICE_META_KEY: value}
    )
    stats = chat.slot._acp_client._handle.last_prompt_stats = SimpleNamespace(event_count=9)
    assert _waiting_for(chat) == said
    stats.event_count += 1  # the engine resumes
    assert _waiting_for(chat) == "none"


def test_an_engine_that_has_not_answered(chat) -> None:
    _run(chat.slot, answered=False)
    assert _waiting_for(chat) == "engine"
    chat.slot._acp_client = None  # still starting
    assert _waiting_for(chat) == "engine"


def test_an_engine_on_its_own_client_that_has_not_answered(chat) -> None:
    from kiro_crew.acp.client import AcpClient

    _run(chat.slot)
    client = AcpClient(acp_backend="claude")
    chat.slot._acp_client = client
    assert _waiting_for(chat) == "engine"  # not spawned yet
    client._spawned = True
    assert _waiting_for(chat) == "engine"  # spawned, nothing back
    client.last_prompt_stats.event_count = 1
    assert _waiting_for(chat) == "none"


def test_a_wait_for_workers(chat) -> None:
    _run(chat.slot)
    chat.slot._acp_client._handle._inflight_tool = SimpleNamespace(
        tool_name="wait", dispatch_ts=1.0
    )
    chat.state.subagents = SimpleNamespace(
        running=[SimpleNamespace(parent_session_key=f"dashboard:{KEY}")]
    )
    assert _waiting_for(chat) == "workers"


def test_a_wait_tool(chat) -> None:
    _run(chat.slot)
    chat.slot._wait_state = {"until": 1}
    assert _waiting_for(chat) == "timer"


def test_stalled_is_the_dashboards_verdict_at_its_threshold(chat, monkeypatch) -> None:
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: 50_000.0)
    monkeypatch.setattr(health, "time", clock)
    _run(chat.slot, answered=False)
    health._turn(chat.state, chat.slot)
    now[0] += session_health.STALL_AFTER_SECS - 1
    assert health._turn(chat.state, chat.slot)["stalled"] is False
    now[0] += 1
    turn = health._turn(chat.state, chat.slot)
    assert turn["stalled"] is True and turn["waiting_for"] == "engine"

    # A turn that waits for a person never is, however long it waits.
    chat.slot._question_pending = True
    assert health._turn(chat.state, chat.slot)["stalled"] is False


def test_last_activity_is_when_the_turn_last_moved(chat, monkeypatch) -> None:
    mono, wall = [1000.0], [50_000.0]
    clock = SimpleNamespace(monotonic=lambda: mono[0], time=lambda: wall[0])
    monkeypatch.setattr(health, "time", clock)
    monkeypatch.setattr(_ChatSlot, "turn_started_wall", lambda _self: 49_900.0)
    _run(chat.slot)
    health._turn(chat.state, chat.slot)
    mono[0] += 90
    wall[0] += 90
    turn = health._turn(chat.state, chat.slot)
    assert (turn["started_at"], turn["last_activity_at"]) == (49_900, 50_000)
    chat.slot._acp_client._handle._ingress_seq += 1
    assert health._turn(chat.state, chat.slot)["last_activity_at"] == 50_090


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alive", "starting", "said"),
    [
        (True, False, "running"),
        (False, False, "stopped"),
        (RuntimeError("cannot say"), False, "unknown"),
        (None, True, "starting"),
        (None, False, "not_started"),
    ],
)
async def test_the_engine_state(chat, alive, starting, said) -> None:
    chat.state.sessions.is_provider_alive = _alive(alive)
    chat.state.sessions.start_in_flight = lambda _key: starting
    assert await health._engine_state(chat.state, chat.slot) == said


# ── sub-agents and workflows: an idle chat with work is not told as idle ─────


def _manager(
    running: list | None = None, queued: int | Exception = 0, delivering: int = 0
) -> SimpleNamespace:
    """The sub-agent manager the dashboard's Reload asks. *running* ``None``: unreadable."""

    async def queued_count_for_async(_key: str) -> int:
        if isinstance(queued, Exception):
            raise queued
        return queued

    return SimpleNamespace(
        running_agents_for=lambda _key: running, queued_count_for_async=queued_count_for_async
    )


def _status(chat) -> str:
    _bind()
    _status_code, body = _get(chat.state)
    assert body["turn"] is None, "no turn runs"
    assert "workers" not in body
    return body["status"]


@pytest.mark.parametrize(
    ("manager", "said"),
    [
        (None, "idle"),
        (_manager([]), "idle"),
        (_manager([{"id": "a1"}]), "unknown"),
        (_manager(None), "unknown"),
        (_manager([], queued=1), "unknown"),
        (_manager([], queued=OSError("store")), "unknown"),
    ],
)
def test_a_chat_with_no_turn_and_kiro_crew_sub_agents(chat, manager, said) -> None:
    chat.state.subagents = manager
    assert _status(chat) == said


def test_a_sub_agent_that_still_delivers_its_result(chat) -> None:
    chat.state.subagents = _manager([])
    chat.slot._subagent_deliveries_inflight = 1
    assert _status(chat) == "unknown"


def _tearing_down(chat) -> None:
    chat.state.subagents.has_current_execution_for = lambda key: key == f"dashboard:{KEY}"


def _in_its_dispatch_window(chat) -> None:
    chat.state.subagents.has_in_memory_pending_work_for = lambda key: key == f"dashboard:{KEY}"


def _pending_work_unreadable(chat) -> None:
    chat.state.subagents.has_in_memory_pending_work_for = lambda _key: None


def _result_queued(chat) -> None:
    from kiro_crew.dashboard.chat_utils_injected_rows import SUBAGENT_COMPLETION_KIND

    chat.slot._queue.append({"id": "q1", "kind": SUBAGENT_COMPLETION_KIND, "text": "done"})


def _held_by_a_stop(chat) -> None:
    chat.slot._held_reports.append({"id": "r1", "text": "done"})


def _synthesis_armed(chat) -> None:
    chat.slot._pending_synthesis = True


#: Each piece of sub-agent work the dashboard counts before it says nothing will wake
#: a chat (``background_wake_absent``).
SUB_AGENT_WORK = [
    _tearing_down,
    _in_its_dispatch_window,
    _pending_work_unreadable,
    _result_queued,
    _held_by_a_stop,
    _synthesis_armed,
]


@pytest.mark.parametrize("work", SUB_AGENT_WORK, ids=lambda f: f.__name__.strip("_"))
def test_sub_agent_work_the_dashboard_counts_is_not_idle(chat, work) -> None:
    chat.state.subagents = _manager([])
    assert _status(chat) == "idle"
    work(chat)
    assert _status(chat) == "unknown"


def test_a_plain_queued_message_is_not_sub_agent_work(chat) -> None:
    chat.state.subagents = _manager([])
    chat.slot._queue.append({"id": "q1", "text": "hello"})
    assert _status(chat) == "idle"


def test_a_workflow_started_from_the_chat(chat) -> None:
    registry = chat.state.workflow_service.registry
    run = SimpleNamespace(session_key="dashboard:another", status="running", task=None)
    registry._runs["wf_1"] = run
    assert _status(chat) == "idle"
    run.session_key = f"dashboard:{KEY}"
    assert _status(chat) == "unknown"
    run.status = "completed"
    assert _status(chat) == "idle"
    chat.state.workflow_service = None  # its runs are not read back yet
    assert _status(chat) == "unknown"


def test_a_chat_that_is_not_open_can_have_sub_agents(chat) -> None:
    chat.state._slots = {}
    chat.state.subagents = _manager([{"id": "a1"}])
    assert _status(chat) == "unknown"


def _bind() -> None:
    _seed()
    members_mod.write_dm_binding(_slug(ORDINARY), member=ORDINARY, slot_key=KEY)


_NOT_READ = {"status": "unknown", "engine": "unknown", "queued": None, "turn": None}


@pytest.mark.parametrize("binding", ["{not json", '{"member_id": "another"}'])
def test_a_binding_that_cannot_be_read_is_not_told_as_no_chat(chat, binding) -> None:
    _bind()
    _run(chat.slot)
    members_mod.dm_binding_path(_slug(ORDINARY)).write_text(binding, encoding="utf-8")
    _status_code, body = _get(chat.state)
    assert {k: body[k] for k in _NOT_READ} == _NOT_READ


def test_a_binding_the_gateway_may_not_look_at_is_not_told_as_no_chat(chat, monkeypatch) -> None:
    """Only a missing file is no thread; a look the OS refuses is a thread this read
    cannot see."""
    _bind()
    _run(chat.slot)

    class _Refused:
        def stat(self):
            raise PermissionError("refused")

        def exists(self):
            return False

        def is_file(self):
            return False

    monkeypatch.setattr(members_mod, "dm_binding_path", lambda _slug: _Refused())
    _status_code, body = _get(chat.state)
    assert {k: body[k] for k in _NOT_READ} == _NOT_READ


def test_a_binding_read_once_decides(chat, monkeypatch) -> None:
    _bind()
    _run(chat.slot)
    real = members_mod.read_dm_binding
    calls: list[str] = []

    def flaky(slug: str) -> dict | None:
        calls.append(slug)
        return None if len(calls) == 1 else real(slug)  # the first read fails

    monkeypatch.setattr(members_mod, "read_dm_binding", flaky)
    _status_code, body = _get(chat.state)
    assert body["status"] != "idle"


@pytest.mark.parametrize("pending", ["unrestored", "restoring", "not_begun"])
def test_a_chat_the_restore_has_not_built_is_not_told_as_idle(chat, pending) -> None:
    _bind()
    chat.state._slots = {}
    if pending == "unrestored":
        chat.state.unrestored_slot_keys = {KEY}
    elif pending == "restoring":
        chat.state.restoring_open_slots = True
    else:  # served, but the restore has not started: startup is still finding chats
        chat.state.slot_list_rebuilding = True
    _status_code, body = _get(chat.state)
    assert {k: body[k] for k in _NOT_READ} == _NOT_READ


# ── the timer ────────────────────────────────────────────────────────────────


@pytest.fixture
def looks(monkeypatch) -> list[Any]:
    seen: list[Any] = []
    real = health._turn

    def look(state, slot):
        seen.append(slot)
        return real(state, slot)

    monkeypatch.setattr(health, "_turn", look)
    monkeypatch.setattr(health, "SAMPLE_SECS", 0)
    return seen


@pytest.mark.asyncio
async def test_a_bots_turn_is_looked_at_until_it_ends(chat, looks) -> None:
    _run(chat.slot)
    health.watch(chat.state, chat.slot)
    watch = health._WATCHES[chat.slot]
    health.watch(chat.state, chat.slot)
    assert health._WATCHES[chat.slot] is watch, "one watch for one chat"
    await async_wait_until(lambda: len(looks) >= 2)
    chat.slot.task = None
    await await_until(watch)
    assert watch.done()


@pytest.mark.asyncio
async def test_only_a_bots_own_chat_is_watched(chat, looks) -> None:
    chat.slot.mode = "chat"
    _run(chat.slot)
    health.watch(chat.state, chat.slot)
    assert chat.slot not in health._WATCHES and not chat.state._background_tasks


# ── the route ────────────────────────────────────────────────────────────────


def _route() -> tuple[str, str, Any]:
    app = web.Application()
    routes_pkg.register_all(app)
    return next(
        (r.method, r.resource.canonical, r.handler)
        for r in app.router.routes()
        if r.method == "GET" and r.resource is not None and r.resource.canonical == PATH
    )


def _get(state: Any, *, who: str = "owner", slug: str = ""):
    async def go(client):
        path = PATH.format(slug=slug or _slug(ORDINARY))
        r = await client.get(path, headers={"X-Test-Auth": who})
        return r.status, await r.json()

    return run_guide_app(go, state, extra_routes=[_route()])


def test_the_read_of_a_running_bot(chat) -> None:
    _seed()
    members_mod.write_dm_binding(_slug(ORDINARY), member=ORDINARY, slot_key=KEY)
    _run(chat.slot)
    chat.slot._question_pending = True
    chat.slot.queue_append("later")

    status, body = _get(chat.state)

    assert status == 200
    turn = body.pop("turn")
    assert body == {
        "object": "bot.health",
        "bot": ORDINARY,
        "status": "running",
        "engine": "running",
        "queued": 1,
        "stall_after_seconds": 600,
    }
    assert set(turn) == {"started_at", "last_activity_at", "waiting_for", "stalled"}
    assert turn["waiting_for"] == "question"


def test_the_read_of_a_bot_that_never_chatted(chat) -> None:
    _seed()
    status, body = _get(chat.state)
    assert status == 200
    assert (body["status"], body["engine"], body["queued"], body["turn"]) == (
        "idle",
        "not_started",
        0,
        None,
    )


def test_an_unknown_bot_is_not_found(chat) -> None:
    _seed()
    status, body = _get(chat.state, slug="nobody")
    assert (status, body["error"]["code"]) == (404, "not_found")


@pytest.mark.parametrize("who", ["app", "internal", "internal-app"])
def test_only_the_machine_owner_reads_it(chat, who) -> None:
    _seed()
    chat.state.sessions = MagicMock()
    status, body = _get(chat.state, who=who)
    assert (status, body["error"]["code"]) == (403, "owner_only")
