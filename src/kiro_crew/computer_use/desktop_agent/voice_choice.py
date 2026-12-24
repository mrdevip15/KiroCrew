"""The duplex voice provider the owner picked, by name.

Kept in the keystone ``duplex_voice_choice.json``, not in ``config.json``: whoever writes
it decides who hears the microphone. READONLY in every sandbox mode, written only by the
owner's ``PUT .../voice-provider``. A missing or malformed file reads as no choice.
"""

from __future__ import annotations

import json
import threading
import time

from kiro_crew.atomic_write import rewrite_in_place
from kiro_crew.config import loader_locations

#: Held across each rewrite, which empties the file first.
_write_lock = threading.Lock()


def chosen() -> str:
    """BLOCKING. The picked provider's name, or ``""``."""
    try:
        raw = json.loads(loader_locations.duplex_voice_choice_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    name = raw.get("provider") if isinstance(raw, dict) else None
    return name if isinstance(name, str) else ""


def choose(name: str) -> None:
    """BLOCKING. Record *name*, or no provider for ``""``. Raises ``OSError``.

    Rewritten in place: a running sandbox bind-mounts this inode read-only, and a
    rename over it would detach that seal.
    """
    path = loader_locations.duplex_voice_choice_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"provider": name, "chosen_at": time.time()} if name else {}
    with _write_lock:
        rewrite_in_place(path, json.dumps(document) + "\n", restrict_to_owner=True)
