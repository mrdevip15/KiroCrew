"""What the server can read from a chat about an item that waits on the person.

``GET /api/notifications/inbox`` gives an item that names a chat ``context: {request,
last_reply, intent?}``, read from what the gateway already holds and never from a model:

- ``request``: the person's newest message in the chat;
- ``last_reply``: the agent's newest text before it stopped or asked, without its
  ``[OPTIONS: ...]`` line and its inline thinking, as the chat draws it;
- ``intent``: the newest live intent of the chat's session summary (``{title,
  initial_intent, progress}``), only while ``session_summary.enabled`` is on and the
  stored summary is current. A summary is never generated for this.

The rows are the slot's in-memory window, the rows the sidebar row reads
(``slot_projection.summary_rows``): no transcript file is opened on the event loop.
Each text is redacted with the chat display battery (``_redact_for_display``, the
seam the transcript read renders through), after its markers are stripped, then cut
to its cap; ``truncated`` says when a cut was made.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

#: Caps, in characters, of each text the context carries.
REQUEST_MAX = 1000
REPLY_MAX = 1500
#: A reply that ends in ``[OPTIONS: ...]`` is itself the item's brief, so more of it is kept.
CHOICE_REPLY_MAX = 6000
INTENT_FIELD_MAX = 500


def _capped(text: str, cap: int) -> dict[str, Any]:
    if len(text) <= cap:
        return {"text": text, "truncated": False}
    return {"text": text[: cap - 1] + "…", "truncated": True}


def context_from_rows(
    rows: Sequence[Mapping[str, Any]], *, reply_max: int = REPLY_MAX, reply_ts: str | None = None
) -> dict:
    """``{request?, last_reply?}`` from *rows*, oldest first; ``{}`` when neither is there.

    Pure: reads only *rows*. A system notice, a sub-agent or workflow envelope and an
    echoed say-nothing reply are not speech and are passed over. With *reply_ts* (a
    choice's ``options_ts``) the reply is the newest one only when it is that row: a
    reply that landed after the slot list read gives no brief rather than another
    reply's text beside this choice.
    """
    from kiro_crew.dashboard.chat_utils_display import _redact_for_display
    from kiro_crew.dashboard.slot_row_memo import _strip_inline_thinking
    from kiro_crew.dashboard.state import _OPTIONS_RE
    from kiro_crew.dashboard.system_notices import is_speech_row
    from kiro_crew.messaging.alternation_echo import is_stored_echo_row

    request = reply = ""
    replied = False
    for row in reversed(rows):
        if request and replied:
            break
        role = row.get("role")
        content = row.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        if is_stored_echo_row(dict(row)) or not is_speech_row(
            role, content, row.get("meta"), variants=row.get("variants")
        ):
            continue
        if role == "user" and not request:
            request = content.strip()
        elif role == "assistant" and not replied:
            # The newest reply only, the one a live choice offers: when it is no more
            # than its [OPTIONS:] line, no older reply stands in for it.
            replied = True
            if reply_ts is not None and str(row.get("ts") or "") != reply_ts:
                continue
            reply = _OPTIONS_RE.sub("", _strip_inline_thinking(content)).strip()
    out: dict[str, Any] = {}
    if request:
        out["request"] = _capped(_redact_for_display(request), REQUEST_MAX)
    if reply:
        out["last_reply"] = _capped(_redact_for_display(reply), reply_max)
    return out


def newest_live_intent(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The summary's newest live intent, as the "Where you left off" row picks it.

    The intent that is not abandoned with the highest ``last_touched_turn``
    (``pickRecap`` in ``website/src/types/sessionSummary.ts``), as ``{title,
    initial_intent, progress}``, each redacted, capped and with ``truncated``.
    """
    from kiro_crew.dashboard.chat_utils_display import _redact_for_display

    intents = (payload or {}).get("intents")
    if not isinstance(intents, list):
        return None
    live = [
        intent
        for intent in intents
        if isinstance(intent, Mapping) and intent.get("status") != "abandoned"
    ]
    if not live:
        return None

    def turn(intent: Mapping[str, Any]) -> int:
        value = intent.get("last_touched_turn")
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    newest = max(live, key=turn)
    out: dict[str, Any] = {}
    for field in ("title", "initial_intent", "progress"):
        value = newest.get(field)
        if isinstance(value, list):
            value = "\n".join(str(line) for line in value if line)
        if isinstance(value, str) and value.strip():
            # Model-written, so redacted with the same display battery as the chat
            # texts above before it is cut.
            out[field] = _capped(_redact_for_display(value.strip()), INTENT_FIELD_MAX)
    return out or None


def _summary_on() -> bool:
    """``session_summary.enabled`` in the live snapshot; off when there is none."""
    from kiro_crew.config import live

    cfg = live.snapshot()
    try:
        return bool(cfg is not None and cfg.session_summary.enabled)
    except AttributeError:
        return False


async def slot_context(
    state: Any, slot: Any, *, choice: bool = False, reply_ts: str | None = None
) -> dict[str, Any] | None:
    """The context of *slot* for an inbox item, or ``None`` when it has none.

    *choice* keeps more of the reply (:data:`CHOICE_REPLY_MAX`), and *reply_ts* names
    the reply it offers (:func:`context_from_rows`). The summary is read
    through ``chat_summary.read_cached_intent_summary``, the one read every summary
    reader uses, which runs off the loop; it is served only when not ``stale``.
    """
    from kiro_crew.dashboard.chat_utils import blocked_links_for_workspace
    from kiro_crew.dashboard.slot_projection import summary_rows

    try:
        rows = list(summary_rows(slot) or [])
    except Exception:  # noqa: BLE001 -- a context that cannot be read is left out
        rows = []
    out = context_from_rows(
        rows, reply_max=CHOICE_REPLY_MAX if choice else REPLY_MAX, reply_ts=reply_ts
    )
    if reply := out.get("last_reply"):
        # The bell draws it as markdown, so a link the chat blocks is blocked here too.
        # Off the loop: the first read of the allowed hosts waits on a file.
        links = await asyncio.to_thread(
            blocked_links_for_workspace, reply["text"], getattr(slot, "workspace", None)
        )
        if links:
            reply["link_blocks"] = links
    log = getattr(state, "conversation_log", None)
    if log is not None and _summary_on():
        from kiro_crew.dashboard.chat_summary import read_cached_intent_summary

        try:
            payload, stale = await read_cached_intent_summary(log, slot)
        except Exception:  # noqa: BLE001 -- an unreadable summary adds nothing
            payload, stale = None, True
        intent = None if stale else newest_live_intent(payload)
        if intent:
            out["intent"] = intent
    return out or None
