"""An approval card its turn does not wait out.

The turn goes on after ``APPROVAL_FOREGROUND_SECS``, the card stays answerable, and a late
answer reaches the agent and the same call made again, once.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from chat_test_helpers import _make_app, _make_state
from turn_harness import APPROVED, Do, SlotSpec, TurnContext, TurnRecord, TurnScript, Wait, run_turn

from kiro_crew.acp.types import (
    EVENT_COMPLETE,
    EVENT_PERMISSION_REQUEST,
    EVENT_TEXT_CHUNK,
    STOP_REASON_END_TURN,
    AcpEvent,
)
from kiro_crew.dashboard import (
    chat_handlers,
    chat_regenerate,
    chat_runner,
    deferred_approvals,
    session_approvals,
    slot_retention,
    stop_report_hold,
)
from kiro_crew.dashboard.chat_utils_injected_rows import APPROVAL_ANSWERED_PROMPT_KIND
from kiro_crew.dashboard.deferred_approvals import APPROVAL_ANSWERED_PREFIX
from kiro_crew.dashboard.state import _ChatSlot
from kiro_crew.testing.clock import ManualClock

_AFTER = AcpEvent(kind=EVENT_TEXT_CHUNK, text="on with the rest")
_DONE = AcpEvent(kind=EVENT_COMPLETE, stop_reason=STOP_REASON_END_TURN)
_WAIT = deferred_approvals.APPROVAL_FOREGROUND_SECS


def _own_turn(events: list[Any], **script: Any) -> TurnScript:
    """A turn the chat's owner started: the kind whose card may outlive it."""
    return TurnScript(events=events, run_kwargs={"_directive_owner_origin": True}, **script)


def _ask(
    request_id: str = "req-1",
    command: str = "make deploy",
    *,
    tool: str = "shell",
    call_id: str = "",
    **words: Any,
) -> AcpEvent:
    return AcpEvent(
        kind=EVENT_PERMISSION_REQUEST,
        request_id=request_id,
        tool_call_id=call_id,
        title=command,
        tool_kind="execute",
        tool_name=tool,
        is_shell=True,
        tool_input=command,
        raw_tool_params={"command": command, **words},
    )


def _mcp_ask(**arguments: Any) -> AcpEvent:
    return AcpEvent(
        kind=EVENT_PERMISSION_REQUEST,
        request_id="r",
        title="send",
        tool_name="send",
        mcp_server_name="mail",
        tool_input=json.dumps(arguments, indent=2),
        raw_tool_params=arguments,
    )


def _click(request_id: str = "req-1", approved: bool = True, reason: str = "") -> Do:
    """A person's click on *request_id*'s card, by the resolver every surface uses."""

    def click(ctx: TurnContext) -> None:
        future = ctx.slot._approval_futures[request_id]
        if reason:
            ctx.slot.set_rejection_reason(request_id, future, reason)
        ctx.state.resolve_slot_approval(ctx.slot, request_id, approved, expected_future=future)

    return Do(click)


def _click_later(secs: float, step: Do) -> Do:
    return Do(
        lambda ctx: asyncio.get_running_loop().call_later(secs, lambda: step.action(ctx)) and None
    )


def _answered(record: TurnRecord, name: str) -> list[tuple[Any, float]]:
    return [(call.args[0], call.at) for call in record.calls(name)]


def _cards(slot: Any) -> list[dict[str, Any]]:
    return [json.loads(row["cls"]) for row in slot.messages if row["role"] == "permission"]


@pytest.fixture
def prompts(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The gateway prompts a chat was handed: ``(kind, text)``."""
    sent: list[tuple[str, str]] = []

    def record(
        self: Any, text: str, run: Callable[..., Any], state: Any, *, gateway_prompt_kind: str = ""
    ) -> None:
        sent.append((gateway_prompt_kind, text))

    monkeypatch.setattr(_ChatSlot, "enqueue_or_run_prompt", record)
    return sent


@pytest.mark.asyncio
async def test_the_turn_goes_on_and_the_card_stays_open(prompts: list) -> None:
    seen: list[Any] = []
    look = Do(
        lambda ctx: seen.append(
            (_cards(ctx.slot), dict(ctx.slot._approval_futures), ctx.slot.to_dict())
        )
    )
    record = await run_turn(_own_turn(events=[_ask(), _AFTER, look, _DONE]))

    assert _answered(record, "reject_tool") == [("req-1", _WAIT)]
    [(cards, futures, chat)] = seen
    shown = chat["pending_approval_info"]["card"]
    named = {**cards[0], "approval_id": "req-1"}
    del named["request_id"]
    assert shown == named, "a page that does not hold the row draws the same card"
    assert [(card.get("resolved"), card["outlives_turn"]) for card in cards] == [(None, "1")]
    assert not record.rows("error"), "nothing expired, so no expiry card"
    assert [row["content"] for row in record.rows("tool")] == [
        "Refused: make deploy (waiting for approval)"
    ]
    [notice] = [call.args[0] for call in record.calls("steer")]
    assert "approval card is still open" in notice
    assert record.stop_reason == STOP_REASON_END_TURN
    assert list(futures) == ["req-1"]


@pytest.mark.asyncio
async def test_a_yes_during_the_turn_lets_the_same_call_run_once(prompts: list) -> None:
    record = await run_turn(
        _own_turn(
            events=[
                Do(lambda ctx: setattr(ctx.slot, "_acp_client", ctx.provider)),
                _ask(description="ship it"),
                Wait(60),
                _click(),
                Wait(1),
                _ask("req-2", description="ship it now"),
                Wait(1),
                _ask("req-3"),
                _DONE,
            ]
        )
    )
    told = [
        call.args[0] for call in record.calls("steer") if APPROVAL_ANSWERED_PREFIX in call.args[0]
    ]
    assert len(told) == 1 and "make deploy" in told[0]
    assert [request for request, _ in _answered(record, "approve_tool")] == ["req-2"]
    # One answer, one run: the third identical call asks again.
    assert [request for request, _ in _answered(record, "reject_tool")] == ["req-1", "req-3"]
    assert prompts == []


@pytest.mark.asyncio
async def test_a_yes_after_the_turn_starts_one_that_can_use_it(prompts: list) -> None:
    record = await run_turn(
        _own_turn(
            events=[_ask(), _click_later(20, _click()), _DONE],
            then=_own_turn(events=[_ask("req-9"), _DONE], user_row=False),
        )
    )
    [(kind, text)] = prompts
    assert kind == APPROVAL_ANSWERED_PROMPT_KIND
    assert text.startswith(APPROVAL_ANSWERED_PREFIX) and "make deploy" in text
    assert record.then is not None
    assert [request for request, _ in _answered(record.then, "approve_tool")] == ["req-9"]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_in_time", [True, False])
async def test_a_call_asked_about_twice_runs_on_one_yes_to_each(
    prompts: list, first_in_time: bool
) -> None:
    """The first yes is not used up by a try whose second ask nobody answered."""

    def folder(request_id: str, call_id: str) -> AcpEvent:
        return _ask(request_id, tool="list_directory", call_id=call_id)

    if first_in_time:
        asked = [_click_later(5, _click()), _ask(call_id="c1"), folder("req-2", "c1")]
    else:
        asked = [_ask(call_id="c0"), _click(), Wait(1), _ask("req-x", call_id="c1")]
        asked.append(folder("req-2", "c1"))
    record = await run_turn(
        _own_turn(
            events=[
                *asked,
                Wait(1),
                _click("req-2"),
                Wait(1),
                _ask("req-3", call_id="c2"),
                folder("req-4", "c2"),
                Wait(1),
                _ask("req-5", call_id="c3"),
                _DONE,
            ]
        )
    )
    approved = [request for request, _ in _answered(record, "approve_tool")]
    assert approved == ["req-1" if first_in_time else "req-x", "req-3", "req-4"]
    assert _answered(record, "reject_tool")[-1][0] == "req-5", "the call ran: it asks again"


@pytest.mark.asyncio
async def test_the_answer_to_a_second_question_names_the_command_first(prompts: list) -> None:
    folder = _ask("req-2", command="List Directory", tool="list_directory", call_id="c1")
    asked = [_click_later(5, _click()), _ask(call_id="c1"), folder]
    await run_turn(_own_turn(events=[*asked, _click_later(20, _click("req-2")), _DONE]))
    [(_, text)] = prompts
    assert text.split("\n")[2] == "make deploy · List Directory"


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "started"), [("", 0), ("use staging", 1)])
async def test_a_no_after_the_turn_starts_one_only_to_pass_on_words(
    prompts: list, reason: str, started: int
) -> None:
    record = await run_turn(
        _own_turn(
            events=[_ask(), _click_later(20, _click(approved=False, reason=reason)), _DONE],
            then=_own_turn(events=[_ask("req-9"), _DONE], user_row=False),
        )
    )
    assert len(prompts) == started
    assert all(reason in text for _, text in prompts)
    # A later ask for the call is a question of its own: it draws a card and waits.
    assert record.then is not None
    assert not record.then.calls("approve_tool")
    assert [request for request, _ in _answered(record.then, "reject_tool")] == ["req-9"]
    assert [json.loads(card["cls"])["request_id"] for card in record.then.approval_cards] == [
        "req-9"
    ]


@pytest.mark.asyncio
async def test_the_same_call_while_its_card_is_open_draws_no_second_card(prompts: list) -> None:
    seen: list[Any] = []
    record = await run_turn(
        _own_turn(
            events=[
                _ask(),
                _ask("req-2"),
                Do(lambda ctx: seen.append(_cards(ctx.slot)) and None),
                _DONE,
            ]
        )
    )
    assert _answered(record, "reject_tool") == [("req-1", _WAIT), ("req-2", _WAIT)]
    assert [card["request_id"] for card in seen[0]] == ["req-1"]


@pytest.mark.asyncio
async def test_a_further_card_is_not_waited_for_until_a_person_answers(prompts: list) -> None:
    record = await run_turn(
        _own_turn(
            events=[
                _ask(),
                _ask("req-2", "make a"),
                _click(),
                Wait(1),
                _ask("req-3", "make b"),
                _DONE,
            ]
        )
    )
    assert _answered(record, "reject_tool") == [
        ("req-1", _WAIT),
        ("req-2", _WAIT),
        ("req-3", 2 * _WAIT + 1),
    ]


@pytest.mark.asyncio
async def test_a_new_request_under_an_open_cards_id_takes_the_card_down(prompts: list) -> None:
    seen: list[Any] = []
    record = await run_turn(
        _own_turn(
            events=[
                _ask(),
                _ask("req-1", "make other"),
                Wait(1),
                Do(lambda ctx: seen.append(_cards(ctx.slot)) and None),
                _click(),
                Wait(1),
                _ask("req-3", "make deploy"),
                _DONE,
            ]
        )
    )
    assert [card.get("resolved") for card in seen[0]] == ["stale", None]
    # The click answered the second request; the first call was never approved.
    assert not record.calls("approve_tool")
    # Logged as the host's, and before the request that took its id.
    log = [
        (call.name, call.kwargs.get("by"))
        for call in record.crew_log
        if call.kwargs.get("approval_id") == "req-1"
    ]
    assert log[:3] == [
        ("on_approval_requested", None),
        ("on_approval_decided", "host"),
        ("on_approval_requested", None),
    ]


@pytest.mark.asyncio
async def test_stop_settles_the_card_and_forgets_its_answer(prompts: list) -> None:
    slots: list[Any] = []

    def stop(ctx: TurnContext) -> None:
        slots.append(ctx.slot)
        chat_handlers._unblock_pending_waits(ctx.state, ctx.slot)

    record = await run_turn(_own_turn(events=[_ask(), Do(stop), Wait(1), _DONE]))
    [slot] = slots
    assert [card["resolved"] for card in _cards(slot)] == ["rejected"]
    assert not slot._deferred_approvals and not slot._late_answers
    assert prompts == []
    # The card outlives its turn on every page, so only this frame takes it down.
    [frame] = record.frames("approval_resolved")
    assert (frame.payload["id"], frame.payload["approved"]) == ("req-1", False)


@pytest.mark.asyncio
async def test_a_yes_older_than_its_hour_is_not_renewed_by_the_turns_end(
    prompts: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = ManualClock()
    clock.install(monkeypatch, deferred_approvals)
    an_hour_on = Do(lambda _ctx: clock.advance(deferred_approvals.LATE_ANSWER_TTL_SECS + 60))
    record = await run_turn(
        _own_turn(
            events=[_ask(), _click(), Wait(1), an_hour_on, _DONE],
            then=_own_turn(events=[_ask("req-9"), _DONE], user_row=False),
        )
    )
    assert len(prompts) == 1
    assert record.then is not None
    assert _answered(record.then, "approve_tool") == [], "the call made again asks again"


@pytest.mark.asyncio
async def test_an_answer_whose_work_ends_while_its_card_closes_is_dropped(
    prompts: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    close = chat_runner._close_approval

    async def close_during_a_stop(card: Any, *args: Any, **kwargs: Any) -> Any:
        closed = await close(card, *args, **kwargs)
        deferred_approvals.drop_late_answers(card.slot)
        return closed

    monkeypatch.setattr(chat_runner, "_close_approval", close_during_a_stop)
    record = await run_turn(_own_turn(events=[_ask(), _click_later(40, _click()), _DONE]))
    assert _answered(record, "approve_tool") == []
    assert prompts == []


@pytest.mark.asyncio
async def test_a_card_whose_row_an_edit_takes_away_is_closed_and_the_call_asks_again(
    prompts: list,
) -> None:
    def cut(ctx: TurnContext) -> None:
        # What an edit, a rewind and a Regenerate do to the rows after the message.
        ctx.slot.messages = [row for row in ctx.slot.messages if row["role"] != "permission"]
        deferred_approvals.retire_cut_cards(ctx.slot, ctx.slot.messages)

    seen: list[Any] = []
    look = Do(lambda ctx: seen.append(_cards(ctx.slot)) and None)
    record = await run_turn(
        _own_turn(events=[_ask(), Do(cut), Wait(1), _ask("req-2"), look, _DONE])
    )
    assert record.frames("approval_resolved")[0].payload["id"] == "req-1"
    assert [(card["request_id"], card.get("resolved")) for card in seen[0]] == [("req-2", None)]
    assert prompts == []


@pytest.mark.asyncio
async def test_a_card_above_the_cut_stays_open(prompts: list) -> None:
    seen: list[Any] = []

    def cut(ctx: TurnContext) -> None:
        deferred_approvals.retire_cut_cards(ctx.slot, ctx.slot.messages)
        seen.append([card.get("resolved") for card in _cards(ctx.slot)])

    await run_turn(_own_turn(events=[_ask(), Do(cut), _DONE]))
    assert seen == [[None]]


@pytest.mark.asyncio
async def test_an_open_card_holds_no_restart_but_keeps_its_tab(prompts: list) -> None:
    seen: list[Any] = []

    def look(ctx: TurnContext) -> None:
        ctx.state.pending_coordinator_approvals = lambda _key: []
        seen.append(
            (
                slot_retention.has_pending_approval(ctx.state, ctx.slot),
                slot_retention.has_pending_approval(ctx.state, ctx.slot, skip_deferred=True),
            )
        )

    await run_turn(_own_turn(events=[_ask(), Do(look), _DONE]))
    assert seen == [(True, False)]


@pytest.mark.asyncio
async def test_a_yes_for_the_session_answers_the_other_open_cards_of_its_kind(
    prompts: list,
) -> None:
    def session_yes(ctx: TurnContext) -> None:
        future = ctx.slot._approval_futures["req-1"]
        session_approvals.note_session_yes(future)
        ctx.state.resolve_slot_approval(ctx.slot, "req-1", True, expected_future=future)

    seen: list[Any] = []
    await run_turn(
        _own_turn(
            events=[
                _ask("req-1", "aws s3 rb s3://bucket-a --force"),
                _ask("req-2", "aws s3 rb s3://bucket-b --force"),
                Do(session_yes),
                Wait(1),
                Do(lambda ctx: seen.append(_cards(ctx.slot)) and None),
                _DONE,
            ]
        ),
        slot=SlotSpec(trust=True),
    )
    assert [(card["request_id"], card.get("resolved")) for card in seen[0]] == [
        ("req-1", "approved"),
        ("req-2", "approved"),
    ]


@pytest.mark.asyncio
async def test_a_call_approved_another_way_closes_the_card_still_open_for_it(prompts: list) -> None:
    seen: list[Any] = []

    def approve(ctx: TurnContext) -> None:
        deferred_approvals.note_call_approved(ctx.slot, _ask("req-2"))
        seen.append([card.get("resolved") for card in _cards(ctx.slot)])

    await run_turn(_own_turn(events=[_ask(), Do(approve), Wait(1), _DONE]))
    assert seen == [["stale"]]
    assert prompts == []


@pytest.mark.asyncio
async def test_a_window_the_owner_chose_is_waited_in_full(prompts: list) -> None:
    record = await run_turn(
        _own_turn(events=[_ask(), _DONE]), config={"agent": {"tool_approval_timeout_secs": 120}}
    )
    assert _answered(record, "reject_tool") == [("req-1", 120)]
    assert not record.rows("error")


@pytest.mark.asyncio
async def test_a_loop_on_the_chat_is_held_when_the_window_would_have_ended(prompts: list) -> None:
    record = await run_turn(
        _own_turn(events=[_ask(), Wait(700), _DONE]), slot=SlotSpec(autonudge=True)
    )
    assert [
        (c.args, c.at) for c in record.autonudge_calls if c.name == "notify_approval_stalled"
    ] == [(("chat-1",), 600)]


@pytest.mark.asyncio
async def test_an_answer_in_time_changes_nothing(prompts: list) -> None:
    record = await run_turn(_own_turn(events=[_ask(), _AFTER, _DONE], answers={"req-1": APPROVED}))
    assert [request for request, _ in _answered(record, "approve_tool")] == ["req-1"]
    assert not record.calls("steer")
    assert prompts == []


@pytest.mark.asyncio
async def test_an_unattended_chat_still_declines_at_its_own_window(prompts: list) -> None:
    record = await run_turn(
        _own_turn(events=[_ask(), _DONE]), slot=SlotSpec(key="worker-1", app="issue-radar")
    )
    assert _answered(record, "reject_tool") == [("req-1", 180)]
    assert record.rows("error")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("rewind", {"ts": "2026-05-21T16:00:02Z", "content": "edited"}),
        ("edit-resend", {"index": 2, "content": "edited"}),
        ("regenerate", {}),
        ("reset-conversation", {"replay": False}),
    ],
)
async def test_each_way_back_closes_the_card_it_leaves_behind(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, route: str, body: dict[str, Any]
) -> None:
    for module in ("chat_rewind", "chat_regenerate"):
        monkeypatch.setattr(f"kiro_crew.dashboard.{module}._run_chat", AsyncMock(return_value=None))
    state = _make_state(tmp_path)
    slot = state.get_or_create_slot("src")
    for role, content, second in (
        ("user", "first", 0),
        ("assistant", "answer", 1),
        ("user", "deploy", 2),
        ("permission", "make deploy", 3),
        ("assistant", "waiting for you", 4),
    ):
        cls = json.dumps({"request_id": "req-1"}) if role == "permission" else f"msg msg-{role[:1]}"
        slot.append(role, content, cls, ts=f"2026-05-21T16:00:0{second}Z")
    slot.drain()
    state.sessions.discard_conversation = AsyncMock(return_value=True)
    state.sessions.get_provider = MagicMock(return_value=None)
    row = slot.messages[3]
    future = _leave_open(slot, row)
    app = _make_app(state)
    for path, handler in (
        ("reset-conversation", chat_handlers.api_chat_slot_reset_conversation),
        ("edit-resend", chat_regenerate.api_chat_slot_edit_resend),
    ):
        app.router.add_post(f"/api/chat/slots/{{slot}}/{path}", handler)
    async with TestClient(TestServer(app)) as client:
        answer = await client.post(f"/api/chat/slots/src/{route}", json=body)
        assert answer.status == 200, await answer.text()
    assert future.done() and not slot._deferred_approvals
    assert json.loads(row["cls"])["resolved"] == "stale"


def _leave_open(slot: Any, row: dict[str, Any]) -> asyncio.Future[str]:
    """Put *slot* where a turn that went on without an answer to the card of *row* leaves it."""
    future = asyncio.get_running_loop().create_future()
    slot.register_approval("req-1", future, row)
    card = MagicMock(crew_log_session="", crew_log_turn=0)
    slot._deferred_approvals["req-1"] = deferred_approvals.DeferredApproval(
        "req-1", future, "k", row, card
    )
    return future


def _chat_with_a_card(rows_before: int, rows_after: int) -> tuple[_ChatSlot, dict[str, Any]]:
    slot = _ChatSlot("chat-1")
    for at in range(rows_before):
        slot.append("assistant", f"before {at}")
    row = slot.append("permission", "make deploy", json.dumps({"request_id": "req-1"}))
    for at in range(rows_after):
        slot.append("assistant", f"after {at}")
    return slot, row


@pytest.mark.asyncio
async def test_a_discarded_conversation_takes_its_cards_and_late_answers(tmp_path: Any) -> None:
    slot, row = _chat_with_a_card(1, 1)
    future = _leave_open(slot, row)
    slot._late_answers["other"] = MagicMock()
    stop_report_hold.drop(_make_state(tmp_path), slot)
    assert future.done() and not slot._deferred_approvals and not slot._late_answers
    assert json.loads(row["cls"])["resolved"] == "stale"


@pytest.mark.asyncio
async def test_an_idle_release_keeps_an_open_cards_row() -> None:
    """The marks that keep Trust from answering the card are read off that row."""
    slot, row = _chat_with_a_card(3, 6)
    future = _leave_open(slot, row)
    slot._dirty = False
    slot._disk_window_len = len(slot.messages)
    slot._append_basis = (None, None, slot._disk_older_count, None, slot.messages[:])
    assert slot.release_saved_head(2) == 3
    assert slot.messages[0] is row and not future.done()


@pytest.mark.asyncio
async def test_a_full_window_closes_the_card_whose_row_it_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("kiro_crew.dashboard.state._MAX_SLOT_MESSAGES", 5)
    slot, row = _chat_with_a_card(0, 4)
    future = _leave_open(slot, row)
    slot._late_answers["newer"] = MagicMock()
    slot.append("assistant", "one more")
    assert row not in slot.messages
    assert future.done() and not slot._deferred_approvals
    assert "newer" in slot._late_answers, "a call still in the chat keeps its yes"


def test_the_key_names_what_runs_and_not_how_it_is_described() -> None:
    key = deferred_approvals.call_key
    assert key(_ask(description="a")) == key(_ask(description="b"))
    assert key(_ask(__tool_use_purpose="a")) == key(_ask(__purpose="b"))
    unnamed = dataclasses.replace(_mcp_ask(id=7), tool_name="", mcp_server_name="")
    assert key(unnamed) == "", "another tool with these arguments would look the same"
    archive, delete = (
        dataclasses.replace(unnamed, harness_tool_id=f"claude#mcp__tracker__{verb}")
        for verb in ("archive", "delete")
    )
    assert key(archive) and key(archive) != key(delete)
    assert key(_mcp_ask(__purpose="a")) == key(_mcp_ask(__tool_use_purpose="b"))
    assert key(_mcp_ask(purpose="a")) != key(_mcp_ask(purpose="b"))
    assert key(_ask()) != key(_ask(command="make deploy PROD=1"))
    assert key(_ask()) != key(_ask(run_in_background=True))
    assert key(AcpEvent(kind=EVENT_PERMISSION_REQUEST, request_id="r", title="t")) == ""


def test_a_yes_to_one_rule_is_no_answer_to_another_and_all_go_once_the_call_is_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(deferred_approvals, "takes_answers", lambda *_a: True)
    slot = _ChatSlot("chat-1")
    keys = [deferred_approvals.deferral_key(slot, None, _ask(), rule) for rule in ("", "a", "b:c")]
    assert len(set(keys)) == 3
    for key in keys:
        slot._late_answers[key] = MagicMock()
    deferred_approvals.note_call_approved(slot, _ask())
    assert not slot._late_answers


@pytest.mark.parametrize("mode", ["yolo", "trust"])
def test_a_modes_answer_ends_with_the_mode(mode: str) -> None:
    """While the mode is on it approves the call itself, before a kept answer is read."""
    row = {"cls": json.dumps({"resolved": mode})}
    slot = _ChatSlot("chat-1")
    for answered, kept in (("approved", False), ("approved_trust_reads", True)):
        answer = chat_runner._answer_kept(row, MagicMock(), answered, allowed=True)
        deferred_approvals.keep_late_answer(slot, "k", answer)
        assert (deferred_approvals.take_late_answer(slot, "k") is not None) is kept


def test_an_answer_nobody_used_in_time_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    slot = _ChatSlot("chat-1")
    clock = ManualClock(monotonic_start=100.0)
    clock.install(monkeypatch, deferred_approvals)
    answer = deferred_approvals.LateAnswer("approved", True, "approved", False, False, "", 200.0)
    deferred_approvals.keep_late_answer(slot, "k", answer)
    clock.advance(100)
    assert deferred_approvals.take_late_answer(slot, "k") is None
    assert not slot._late_answers
