"""Approval cards whose turn went on without the answer.

A chat's turn waits :func:`foreground_secs` for its approval card. With no answer by
then, the call is declined for now, the agent is told the card is still open and goes on
with other work, and the card stays answerable: its future, its row and every surface
that can answer it are the ones it was drawn with. This module holds what outlives the
turn's wait, on the slot and in memory only:

* the open cards (``_ChatSlot._deferred_approvals``), by request id;
* the answers that came later (``_ChatSlot._late_answers``), by the call they are for.

An answer is for one call. It is keyed by what that call would run
(:func:`call_key`), it is used once, by the same call made again in the same chat, and
that call passes every gate again before the answer counts. Nothing here approves a
call no person or mode answered for, and a gateway restart drops both, so the call then
draws a new card.

``chat_turn/approval_defer.py`` owns the flow; spec:
``docs/system-specs/modules/learn-cron-dashboard.md`` (Approval prompts).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from kiro_crew.agent_sdk.tool_input import is_tool_purpose_key
from kiro_crew.config import KiroCrewConfig
from kiro_crew.constants import TOOL_APPROVAL_TIMEOUT
from kiro_crew.dashboard.deny_override import _crew_is_owners_alone
from kiro_crew.dashboard.grant_answers import takes_answers
from kiro_crew.dashboard.state import _mark_permission_resolved
from kiro_crew.trust_patterns import extract_bash_command

logger = logging.getLogger(__name__)

#: How long a turn waits for a card before it goes on without the answer, while
#: ``agent.tool_approval_timeout_secs`` holds its default. A window the owner chose is
#: waited in full.
APPROVAL_FOREGROUND_SECS = 30.0

#: How long the note that carries a card outside the dashboard can answer it, when the
#: card outlives its turn's wait.
CARD_NOTE_TTL_SECS = 86400.0

#: How long a late answer waits for its call to be made again.
LATE_ANSWER_TTL_SECS = 3600.0

#: Leads the prompt that tells the agent of an answer that came after its turn went on.
APPROVAL_ANSWERED_PREFIX = "[Approval answered]"

#: Shell arguments that only describe the command. The model words them anew each time
#: it makes the call, and they change nothing about what runs.
_DESCRIPTIVE_SHELL_ARGS = frozenset({"description", "explanation", "purpose", "reason", "summary"})


@dataclass(eq=False)
class DeferredApproval:
    """One open card whose turn went on."""

    request_id: str
    future: "asyncio.Future[str]"
    key: str
    row: dict[str, Any]
    #: What closing it needs (``chat_turn/approval_close._OpenApproval``).
    card: Any
    #: Nothing can answer this card any more (:func:`retire`).
    retired: bool = False
    #: The yeses, by key, this same call already had: a backend can ask more than once for
    #: one call (the command, then its folder). The call did not run, so they are not used.
    earlier: list[tuple[str, LateAnswer]] = field(default_factory=list)


@dataclass(eq=False)
class LateAnswer:
    """What a card was answered with after its turn went on, for one call."""

    outcome: str
    #: Whether the call may run. A rejection answers no later request: the person may ask
    #: for the call again, so it then draws a card.
    allowed: bool
    #: The ``resolved`` value the card's row took: the call made again is audited the same.
    resolved: str
    #: Turning a mode on was the answer. While it is on it approves the call made again by
    #: itself, so once it is off nothing of it is left here either.
    by_mode: bool
    session_yes: bool
    reason: str
    expires_at: float
    #: What the person said yes to, for the prompt about a later question on the same call.
    title: str = ""


#: The event fields a harness states a tool's name in. None is read off the model's text.
_TOOL_NAME_FIELDS = ("mcp_server_name", "tool_name", "harness_tool_id", "deepseek_tool_name")


def foreground_secs(window: float) -> float:
    """How much of *window* a turn waits for a card that may outlive the wait."""
    try:
        configured = float(KiroCrewConfig.load().agent.tool_approval_timeout_secs)
    except Exception:
        logger.debug("approval-window config unavailable; using default", exc_info=True)
        configured = TOOL_APPROVAL_TIMEOUT
    if configured > 0 and configured != TOOL_APPROVAL_TIMEOUT:
        return window
    return min(window, APPROVAL_FOREGROUND_SECS)


def call_key(event: Any) -> str:
    """What names the call *event* asks for, or ``""`` when its tool or arguments are not known.

    Two calls share a key only when they would do the same: the tool, its server, its
    folder and every argument that is not a mere description. Kept in memory, never shown.
    """
    raw = getattr(event, "raw_tool_params", None)
    shown = getattr(event, "tool_input", "") or ""
    if not isinstance(raw, Mapping):
        if not shown or getattr(event, "tool_input_redacted", False):
            return ""
        raw = {}
    raw = {name: value for name, value in raw.items() if not is_tool_purpose_key(name)}
    names = [str(getattr(event, field, "") or "") for field in _TOOL_NAME_FIELDS]
    is_shell = bool(getattr(event, "is_shell", False))
    if not is_shell and not any(names[1:]):
        # Some harnesses name no tool on a request: two of them would look the same here.
        return ""
    if is_shell:
        raw = {name: value for name, value in raw.items() if name not in _DESCRIPTIVE_SHELL_ARGS}
        shown = extract_bash_command(shown) or shown
    else:
        shown = _without_purpose(shown)
    try:
        named = json.dumps(
            [
                names,
                getattr(event, "tool_kind", "") or "",
                is_shell,
                str(getattr(event, "session_cwd", "") or ""),
                raw,
                shown,
            ],
            sort_keys=True,
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(named.encode("utf-8", "surrogatepass")).hexdigest()


def _without_purpose(shown: str) -> str:
    """A call's shown arguments less the purpose line; text that is no JSON object as it is."""
    try:
        parsed = json.loads(shown)
    except ValueError:
        return shown
    if not isinstance(parsed, dict):
        return shown
    kept = {name: value for name, value in parsed.items() if not is_tool_purpose_key(name)}
    return json.dumps(kept, sort_keys=True)


def deferral_key(slot: Any, turn: Any, event: Any, rule: str = "") -> str:
    """The key *event*'s card may outlive its turn's wait under, or ``""`` when it may not.

    Only the chat agent's own call, on a turn that follows the chat's mode
    (``grant_answers.takes_answers``): the turn that makes the call again is one of the
    chat's own, so an answer given for a channel's, an app's or a card's text would
    otherwise reach a turn with more authority than the one it was given in. Not under
    the Shared Crew preview, where a teammate may stand behind a background turn.

    *rule* is the deny rule the card asks to pass, when it asks for that: a command can
    break two, and a yes to one is no answer to the other's card.
    """
    if getattr(event, "sub_session_id", "") or getattr(event, "native_child_call", False):
        return ""
    if not takes_answers(slot, turn) or not _crew_is_owners_alone():
        return ""
    key = call_key(event)
    return f"{key}:{rule}" if key and rule else key


def is_waiting(slot: Any, key: str) -> bool:
    """Whether the call *key* names already has an open card its turn went on from."""
    return bool(key) and any(
        (entry.key == key or any(key == had for had, _ in entry.earlier))
        and not entry.future.done()
        for entry in getattr(slot, "_deferred_approvals", {}).values()
    )


def is_deferred(slot: Any, request_id: str, future: Any) -> bool:
    """Whether *future* is an open card's whose turn went on, so no turn waits on it."""
    entries = getattr(slot, "_deferred_approvals", None)
    entry = entries.get(request_id) if isinstance(entries, dict) else None
    return entry is not None and entry.future is future


def retire(slot: Any, request_id: str) -> None:
    """Settle the open card *request_id* names, unanswered, and close it on every surface.

    For a card nothing can answer any more: a new request is about to take its id (a
    backend numbers requests per connection, so a chat whose session came back can ask
    under an id an open card still holds), or :func:`retire_cards_outside`.
    """
    # Imported here: the gateway's boot path loads this module, and the crew log is optional.
    from kiro_crew.crew_log import emit as crew_log_emit

    entry = slot._deferred_approvals.pop(request_id, None)
    if entry is None or entry.future.done():
        return
    entry.retired = True
    # Logged now, not when the waiter wakes: the request that takes the id is logged first
    # by then, and this decision would be read as its answer.
    crew_log_emit.on_approval_decided(
        entry.card.crew_log_session,
        entry.card.crew_log_turn,
        approval_id=request_id,
        decision="rejected",
        by="host",
    )
    entry.card.log_closed = True
    _mark_permission_resolved([entry.row], request_id, "stale", only_if_pending=True)
    entry.future.set_result("rejected")


def retire_cards_outside(slot: Any, kept: Iterable[dict[str, Any]]) -> None:
    """Retire each open card whose row is not one of the *kept* rows."""
    kept_ids = {id(row) for row in kept}
    for request_id, entry in list(slot._deferred_approvals.items()):
        if id(entry.row) not in kept_ids:
            retire(slot, request_id)


def retire_cut_cards(slot: Any, kept: Iterable[dict[str, Any]]) -> None:
    """The chat goes back to *kept* rows: retire each open card outside them.

    The work those cards were for is gone from the conversation, and so is every late
    answer. The same call made again in the new turn draws a card of its own.
    """
    retire_cards_outside(slot, kept)
    drop_late_answers(slot)


def open_card_rows(slot: Any) -> list[dict[str, Any]]:
    """The open cards' rows, which outlive the transcript window they were written to."""
    entries = getattr(slot, "_deferred_approvals", None)
    return [entry.row for entry in entries.values()] if isinstance(entries, dict) else []


def first_open_row(slot: Any, end: int) -> int:
    """The index of the first of *slot*'s oldest *end* rows that is an open card's, else *end*."""
    open_ids = {id(row) for row in open_card_rows(slot)}
    return next((at for at, row in enumerate(slot.messages[:end]) if id(row) in open_ids), end)


def turn_waits_on_approval(slot: Any) -> bool:
    """Whether *slot*'s running turn is parked on an approval card.

    An open card is not proof of that: a turn that went on leaves its card open.
    """
    return any(
        not future.done() and not is_deferred(slot, request_id, future)
        for request_id, future in slot._approval_futures.items()
    )


def keep_late_answer(slot: Any, key: str, answer: LateAnswer) -> None:
    """Keep *answer* for the next call named *key*."""
    slot._late_answers[key] = answer


def late_answer_waits(slot: Any, key: str, answer: LateAnswer) -> bool:
    """Whether *answer* is still unused, and no Stop dropped it."""
    return slot._late_answers.get(key) is answer


def take_late_answer(slot: Any, key: str) -> LateAnswer | None:
    """The approval kept for the call *key* names, removed; ``None`` when no person's is in time."""
    answer = slot._late_answers.get(key) if key else None
    if answer is None or not answer.allowed:
        return None
    del slot._late_answers[key]
    return answer if not answer.by_mode and time.monotonic() < answer.expires_at else None


def note_call_approved(slot: Any, event: Any) -> None:
    """Drop what is left of *event*'s earlier ask: the call is approved now, by any route.

    A mode turned on, a pattern saved or a yes for the session approves the call made
    again before it reaches the card's path. A leftover answer, or an open card answered
    after that, would have the agent told to make the call a second time. A sub-agent's
    call is not the chat's own: it uses up nothing here.
    """
    if getattr(event, "sub_session_id", "") or getattr(event, "native_child_call", False):
        return
    answers = getattr(slot, "_late_answers", None)
    entries = getattr(slot, "_deferred_approvals", None)
    if not answers and not entries:
        return
    key = call_key(event)
    if not key:
        return
    if isinstance(answers, dict):
        for kept in [kept for kept in answers if kept.partition(":")[0] == key]:
            del answers[kept]
    if isinstance(entries, dict):
        for request_id in [
            rid for rid, entry in entries.items() if entry.key.partition(":")[0] == key
        ]:
            retire(slot, request_id)


def drop_late_answers(slot: Any) -> None:
    """Forget every late answer: the work they were given for has ended.

    The dict is replaced, not emptied, so an answer still on its way here can tell
    (``approval_defer._finish_deferred``).
    """
    if isinstance(getattr(slot, "_late_answers", None), dict):
        slot._late_answers = {}
