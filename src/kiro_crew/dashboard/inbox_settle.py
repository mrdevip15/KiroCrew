"""Settle the stored notes a chat's live ``[OPTIONS:]`` reply mirrors once it is answered.

One wait can reach the Smart notification inbox twice: as the chat's live choice and as
a stored note cut from the same reply (``notifications.inbox.same_wait``). The answer
lands as a live user row in that chat, whichever path sent it (the bell, the chat, the
inbox route, another device or a chat app), or as a follow-up note chip's note, so the
gateway reads the mirrored notes at that point, once, instead of each client doing it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_pending: set[asyncio.Task[Any]] = set()


def settle_answered(state: Any, slot_key: str, reply: Callable[[], str]) -> None:
    """Read every unread waiting note that mirrors *reply*, the live choice of *slot_key*
    that a row being appended now answers.

    *reply* gives the reply's ``options_ts`` as the slot list offers it (the slot's
    ``live_choice``), and is called only when an unread waiting note names this chat,
    so the answered reply is the listed one. It runs whatever Smart notification is set to:
    the setting decides which notes are stamped waiting, and a wait stamped while it
    was on is still answered after it is turned off. Called from the slot's live append,
    before the row is added. Never raises: settling must not cost the message.
    """
    try:
        from kiro_crew.notifications import inbox

        if state is None:
            return
        log = getattr(state, "_notification_log", None) or []
        if not any(
            not note.get("acked")
            and inbox.is_waiting(note)
            and str(note.get("slot") or "") == slot_key
            for note in log
        ):
            return
        reply_ts = reply()
        if not reply_ts:
            return
        names = {
            note.get("ts")
            for note in log
            if not note.get("acked")
            and inbox.is_waiting(note)
            and inbox.same_wait(note, slot=slot_key, reply_ts=reply_ts)
        }
        if not names:
            return
        loop = asyncio.get_running_loop()
        # Saved first, then read in memory and announced; a Mark unread that arrives
        # meanwhile wins (``NotificationCoordinator.acknowledge_visible``).
        task = loop.create_task(
            state.acknowledge_visible_notifications(lambda note: note.get("ts") not in names)
        )
        _pending.add(task)
        task.add_done_callback(_pending.discard)
    except RuntimeError:
        return
    except Exception:  # noqa: BLE001 -- settling must never cost the message
        logger.debug("could not settle the notes an answered reply mirrors", exc_info=True)
