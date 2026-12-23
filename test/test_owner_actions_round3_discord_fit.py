"""Discord asks an owner question only when the whole prompt fits one message.

What is pinned: Discord cuts a message at 2000 characters but keeps its buttons, so an
owner question longer than that is not posted (no Approve under a hidden fact); it
answers ``None``, no surface, and retires the armed nonce.
"""

from __future__ import annotations

import pytest
from test_discord_spawn_approval_delivery import _armed_nonces, _dispatcher

from kiro_crew.discord import transport_dispatch as dispatch_mod
from kiro_crew.discord.renderer import DiscordApprovalDecider
from kiro_crew.messaging import spawn_approval_delivery as seam

pytestmark = pytest.mark.usefixtures("healthy_host_memory")


@pytest.fixture(autouse=True)
def _clean(_floor_monkeypatch):
    async def _permitted(_channel: str) -> bool:
        return True

    _floor_monkeypatch.setattr(dispatch_mod, "channel_inbound_permitted", _permitted)
    _floor_monkeypatch.setattr(seam, "channel_inbound_permitted", _permitted)
    DiscordApprovalDecider._NONCES.clear()
    yield
    DiscordApprovalDecider._NONCES.clear()


@pytest.mark.asyncio
async def test_an_owner_question_too_long_for_one_message_is_not_asked() -> None:
    d, cli, _ = _dispatcher({"u1"})
    text = "Fleet asks to discard files. files: " + "f" * 2100 + "; checkout: main."

    answer = await d.deliver_owner_question("abc", text, d._session_key("u1"))

    assert answer is None, "a cut prompt must not carry Approve"
    assert getattr(cli, "sent", []) == []
    assert _armed_nonces() == {}
