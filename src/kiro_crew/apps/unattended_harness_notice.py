"""The one bell note that says apps' unattended tasks run on KAS, not the chosen harness.

A cold unattended task on a harness whose permission requests are not known is sent to
KAS (``agent_turn_unattended.unattended_backend_override``) while every chat stays on the
owner's harness. The owner is told once per data home, right before the first such claim,
so a KAS that is not signed in is explained too. Claimed with an ``O_EXCL`` marker before
the note goes out, as ``crewmate_harness_notice.deliver_moved`` does.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Claimed once per data home, right before the note is delivered.
MARKER_FILENAME = "announced-unattended-tasks-on-kas"

NOTE_KIND = "agent"
NOTE_CHANNEL = "system.agent"
NOTE_URL = "/settings/kiro-account"


def _claim() -> bool:
    """Create the marker exclusively. ``True`` only for the caller that made it. Blocking."""
    from kiro_crew.config.paths import config_dir

    try:
        path = config_dir() / MARKER_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError:
        logger.warning("could not claim the unattended tasks notice", exc_info=True)
        return False
    os.close(fd)
    return True


async def deliver(notify: Callable[..., Any] | None, app: str) -> bool:
    """Post the note through *notify* (``state.notify``) for *app*'s task, once per data home.

    Returns whether it went out. Without a bell nothing is claimed. Never raises: an
    informational note must not fail the task.
    """
    if notify is None:
        return False
    try:
        if not await asyncio.to_thread(_claim):
            return False
        from kiro_crew.crewmate_harness import harness_label

        kas = harness_label("kas")
        notify(
            NOTE_KIND,
            f"Unattended app tasks now use {kas}",
            f"Tasks an app runs with nobody watching, such as {app}'s, use {kas} because "
            "Kiro Crew can't yet check every action of the agent picked in Settings → Agent "
            "Harness. Your chats stay on that agent. These tasks use your Kiro account: if "
            "one can't start, sign in under Settings → Kiro account.",
            url=NOTE_URL,
            channel=NOTE_CHANNEL,
        )
    except Exception:  # noqa: BLE001 - an informational note must never fail a task
        logger.warning("could not deliver the unattended tasks notice", exc_info=True)
        return False
    return True
