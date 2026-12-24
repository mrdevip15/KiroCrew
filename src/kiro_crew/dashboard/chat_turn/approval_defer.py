"""An approval card its turn does not wait out: the call is declined for now, the agent goes
on, and the answer that comes later reaches the agent and the same call made again."""

from __future__ import annotations

import asyncio
import functools
import time
from typing import TYPE_CHECKING, Any

from kiro_crew.dashboard import deferred_approvals
from kiro_crew.dashboard.chat_utils import HOST_DECLINE_CAUSE_META_KEY
from kiro_crew.dashboard.deny_override import override_decision
from kiro_crew.dashboard.grant_answers import answered_by_a_mode, swept_by_yolo
from kiro_crew.dashboard.state import parse_cls_meta, row_mid
from kiro_crew.deny_notice import (
    DENY_CAUSE_APPROVAL_DEFERRED,
    REFUSED_TURN_RESUME_MAX,
    host_reject_kwargs,
    steer_notice_into_refused_turn,
)
from kiro_crew.tool_row_prefix import tool_row

if TYPE_CHECKING:
    from collections.abc import Callable

    from kiro_crew.dashboard.chat_runner import _log_task_exception, _run_chat, logger, sel
    from kiro_crew.dashboard.chat_turn.approval_close import _close_approval, _OpenApproval
    from kiro_crew.dashboard.chat_turn.deny_chokepoints import (
        _redact_display_text,
        _reject_attributed,
        _steer_policy_notice,
    )
    from kiro_crew.dashboard.chat_turn.host_refusals import _take_over_refusal
    from kiro_crew.dashboard.chat_turn.tool_rows import _tool_meta
    from kiro_crew.dashboard.chat_turn.turn_locals import _ChatTurn

#: What the agent reads as the reason its call did not run yet.
_WAITING_REASON = "waiting for approval"
#: The most of a call's own text the prompt about its answer repeats.
_ANSWER_INPUT_MAX = 2000


async def _defer_approval(
    turn: _ChatTurn,
    event: Any,
    card: _OpenApproval,
    key: str,
    *,
    session_kinds: tuple[str, ...],
    settle_by_session: Callable[[], Any],
    hold_loops_after: float,
) -> None:
    """Let *turn* go on while *card*, for the call *key* names, stays open.

    A yes for the session that covers *session_kinds* still answers it, by
    *settle_by_session* (``session_approvals.answered_with``).
    *hold_loops_after* is how much of the configured approval window is left: a
    monitoring loop on the chat is held once it passes, as it is for an expired card.
    """
    slot = turn.slot
    earlier = turn._call_yeses.pop(event.tool_call_id or "", [])
    entry = slot._deferred_approvals[card.request_id] = deferred_approvals.DeferredApproval(
        card.request_id,
        card.future,
        key,
        card.row,
        card,
        earlier=earlier,
    )
    turn._approval_deferred = True
    # Before the first await below: a turn cancelled there still leaves a card someone
    # closes.
    task = asyncio.create_task(
        _finish_deferred(
            turn,
            entry,
            # The call's first question names it best: the command, before its folder.
            " · ".join([*(yes.title for _, yes in earlier), _named_call(event, card)]),
            session_kinds=session_kinds,
            settle_by_session=settle_by_session,
            hold_loops_after=hold_loops_after,
        )
    )
    turn.state._background_tasks.add(task)
    task.add_done_callback(turn.state._background_tasks.discard)
    task.add_done_callback(_log_task_exception)
    await _decline_for_now(turn, event)


def _hold_yes(
    turn: _ChatTurn, event: Any, key: str, row: dict[str, Any], future: asyncio.Future[str]
) -> None:
    """Remember the yes *event* just got, until its call runs or a further ask is put off."""
    if key and event.tool_call_id:
        yes = _answer_kept(row, future, future.result(), allowed=True)
        yes.title = _redact_display_text(event.title or "")
        turn._call_yeses.setdefault(event.tool_call_id, []).append((key, yes))


def _answer_kept(
    row: dict[str, Any],
    future: asyncio.Future[str],
    answered: str,
    *,
    allowed: bool,
    reason: str = "",
) -> deferred_approvals.LateAnswer:
    """What the card of *row* was answered with, for the same call made again."""
    from kiro_crew.dashboard import session_approvals

    return deferred_approvals.LateAnswer(
        # The chat's read-only auto-approve is already on: the call needs only its yes.
        outcome="approved" if answered == "approved_trust_reads" else answered,
        allowed=allowed,
        resolved=str((parse_cls_meta(row.get("cls") or "") or {}).get("resolved") or ""),
        # "Trust reads" is also the person's own yes to a call that is no read.
        by_mode=answered != "approved_trust_reads"
        and (swept_by_yolo(row) or answered_by_a_mode(row)),
        session_yes=session_approvals.is_session_yes(future),
        reason=reason,
        expires_at=time.monotonic() + deferred_approvals.LATE_ANSWER_TTL_SECS,
    )


async def _decline_for_now(turn: _ChatTurn, event: Any) -> None:
    """Decline *event* because its card is still open, and tell the agent so."""
    slot = turn.slot
    title = _redact_display_text(event.title or "")
    sel().log_tool_invocation(
        session_key=turn.session_key,
        agent=slot.agent or "kirocrew",
        source="dashboard",
        tool_name=title,
        tool_kind=event.tool_kind,
        outcome="rejected",
        request_id=event.request_id,
        metadata={"reason": DENY_CAUSE_APPROVAL_DEFERRED},
    )
    reason = host_reject_kwargs(event, _WAITING_REASON, cause=DENY_CAUSE_APPROVAL_DEFERRED).get(
        "reason", ""
    )
    steered: list[str] = []
    await _steer_policy_notice(
        turn.client,
        title,
        _WAITING_REASON,
        steered,
        cause=DENY_CAUSE_APPROVAL_DEFERRED,
        reason_sent=bool(reason),
        checkin_slot=slot,
    )
    await _reject_attributed(turn.client, event.request_id, attribution="steered", reason=reason)
    if steered or reason:
        slot.append(
            "tool",
            tool_row("refused", f"{title} ({_WAITING_REASON})"),
            "msg msg-tool",
            meta={
                **(_tool_meta(event) or {}),
                HOST_DECLINE_CAUSE_META_KEY: DENY_CAUSE_APPROVAL_DEFERRED,
            },
        )
        return
    # This backend takes no word during a turn, and may end the turn on the rejection:
    # the refusal recovery tells the agent, within its own cap.
    _take_over_refusal(
        turn,
        title,
        _WAITING_REASON,
        DENY_CAUSE_APPROVAL_DEFERRED,
        owed=slot._refusal_recovery_depth < REFUSED_TURN_RESUME_MAX,
    )


def _named_call(event: Any, card: _OpenApproval) -> str:
    """How the prompt about the answer names the call: its title and, when short, its input."""
    title = _redact_display_text(event.title or "")
    shown = str(card.meta.get("tool_input") or "")
    if not shown or shown == title or len(shown) > _ANSWER_INPUT_MAX:
        return title
    return f"{title}\n{shown}"


async def _finish_deferred(
    turn: _ChatTurn,
    entry: deferred_approvals.DeferredApproval,
    named: str,
    *,
    session_kinds: tuple[str, ...],
    settle_by_session: Callable[[], Any],
    hold_loops_after: float,
) -> None:
    """Wait for *entry*'s answer however long it takes, close its card, and pass it on."""
    from kiro_crew.dashboard import session_approvals

    card, key = entry.card, entry.key
    chat, future = card.slot, card.future
    answered = "rejected"
    cancelled = False
    try:
        with session_approvals.answered_with(chat, session_kinds, settle_by_session):
            done, _ = await asyncio.wait({future}, timeout=max(0.0, hold_loops_after))
            if not done:
                _hold_loops(chat)
                await asyncio.wait({future})
        answered = future.result()
        answers = chat._late_answers
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        # An override card is approved by its own answers alone (``override_decision``).
        is_override = bool(card.meta.get("deny_override"))
        decided = override_decision(answered)[0] if is_override else answered
        if chat._deferred_approvals.get(card.request_id) is entry:
            del chat._deferred_approvals[card.request_id]
        reason, stopped = await _close_approval(
            card, decided, host_cancelled=cancelled or entry.retired
        )
    if entry.retired or stopped:
        # Nobody answered. The row was settled before the future, so the close above told
        # no page: this card has no turn whose end clears it there.
        from kiro_crew.dashboard.interaction_coordinator import native_resolution_target

        card.state.broadcast_ws(
            "approval_resolved",
            {
                "id": card.request_id,
                "approved": False,
                "slot": chat.key,
                **native_resolution_target(row_mid(card.row)),
            },
        )
        card.state.push_slots_update()
        return
    turn._approval_deferred = False
    allowed = decided in ("approved", "approved_trust_reads")
    if answered == "approved_trust_reads":
        await _trust_reads(card.state, chat)
    if chat._late_answers is not answers:
        # The work ended while the card closed (that can wait on Slack).
        return
    if allowed and session_approvals.is_session_yes(future) and not is_override:
        # Now, not when the call is made again: it answers the other open cards of the
        # same kinds. An override's scope is kept once its call is judged again.
        session_approvals.remember(chat, session_kinds)
    answer = _answer_kept(card.row, future, answered, allowed=allowed, reason=reason)
    earlier = entry.earlier if allowed else []
    for asked, yes in (*earlier, (key, answer)):
        yes.expires_at = answer.expires_at
        deferred_approvals.keep_late_answer(chat, asked, yes)
    await _pass_on_answer(
        card.state,
        chat,
        key,
        answer,
        _answer_text(named, allowed, reason),
    )


def _hold_loops(slot: Any) -> None:
    """Hold a monitoring loop on *slot*: nobody answered for the whole approval window."""
    try:
        from kiro_crew.autonudge import get_instance  # circular: autonudge -> chat_runner

        service = get_instance()
        if service is not None:
            service.notify_approval_stalled(slot.key)
    except Exception:
        logger.debug("autonudge.notify_approval_stalled failed", exc_info=True)


async def _trust_reads(state: Any, slot: Any) -> None:
    """Turn on the chat's read-only auto-approve, as a card's "trust reads" answer asks."""
    slot._trust_reads = True
    # A person chose this slot's mode: its creator's changes stop reaching it.
    slot._posture_inherited = False
    from kiro_crew.dashboard import mode_scope

    # On disk before the approved call runs; a refused write raises the not-saved notice.
    await mode_scope.record_or_notify(state)
    # A Kiro Workflows step that asked under this chat's previous mode is
    # judged again. The answer approves this one request and no other held
    # call, the chat's own or a step's.
    from kiro_crew.dashboard.kas_workflow_triggers import recheck_step_approvals

    await recheck_step_approvals()


def _answer_text(named: str, allowed: bool, reason: str) -> str:
    """What the agent is told about the answer to the call *named*."""
    if allowed:
        return (
            f"{deferred_approvals.APPROVAL_ANSWERED_PREFIX}\n"
            f"The person approved the call that was waiting for approval:\n{named}\n\n"
            "It has not run. If you have not made it again since, make the same call now, "
            "with exactly the same arguments, then finish the work that waited for it. If "
            "it already ran, do not run it again."
        )
    why = f" They wrote: {_redact_display_text(reason)}" if reason else ""
    return (
        f"{deferred_approvals.APPROVAL_ANSWERED_PREFIX}\n"
        f"The person rejected the call that was waiting for approval:\n{named}\n\n"
        f"It did not run.{why} Do not make it again."
    )


async def _pass_on_answer(
    state: Any,
    slot: Any,
    key: str,
    answer: deferred_approvals.LateAnswer,
    text: str,
) -> None:
    """Tell the agent about *answer*: inside the turn that runs now, else in a turn of its own.

    A turn that has not used an approval by its end is followed by one that can, so an
    approved call is never left waiting for a person's next message. Its hour still counts
    from the click: past it, the call made again draws a new card. A plain rejection
    starts no turn: the agent was already told to do without the call.
    """
    task = slot.task
    told = False
    if task is not None and not task.done():
        told = await steer_notice_into_refused_turn(slot._acp_client, text)
        await asyncio.wait({task})
    if not deferred_approvals.late_answer_waits(slot, key, answer):
        return
    if not answer.allowed and (told or not answer.reason):
        return
    if slot.is_closing or state._slots.get(slot.key) is not slot:
        return
    from kiro_crew.dashboard.chat_utils_injected_rows import APPROVAL_ANSWERED_PROMPT_KIND

    slot.enqueue_or_run_prompt(
        text,
        functools.partial(_run_chat, _synthetic_payload=True, _text_injected=True),
        state,
        gateway_prompt_kind=APPROVAL_ANSWERED_PROMPT_KIND,
    )
    state.push_slots_update()
