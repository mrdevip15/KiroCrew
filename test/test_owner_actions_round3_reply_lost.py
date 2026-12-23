"""A lost reply from core reads as an unknown outcome, never as a refusal."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from kiro_crew.apps.owner_actions_sdk import envelope
from kiro_crew.mcp_tools import app_tools_owner_actions as relay_mod


def _tool(timeout: int = 120) -> Any:
    return SimpleNamespace(decl=SimpleNamespace(timeout_seconds=timeout, result="json"))


def test_a_lost_reply_is_an_unknown_outcome_to_check_before_retrying(monkeypatch) -> None:
    monkeypatch.setattr(
        relay_mod.mcp_core,
        "_post",
        lambda *a, **k: {"error": "timed out", "transport_error": True},
    )
    monkeypatch.setattr(relay_mod.mcp_core, "require_strict_session_key", lambda r: ("k", ""))
    out = relay_mod.relay("fleet_attach", _tool(), envelope("host.attach", {}), 0.0)
    answer = out["owner_action"]
    assert answer["state"] == relay_mod.UNKNOWN != "refused"
    assert answer["code"] == relay_mod.REPLY_LOST and answer["kind"] == "host.attach"
    assert "check" in answer["message"] and "error" not in answer


def test_a_definite_failure_still_reads_as_a_refusal(monkeypatch) -> None:
    monkeypatch.setattr(relay_mod.mcp_core, "_post", lambda *a, **k: {"error": "bad key"})
    monkeypatch.setattr(relay_mod.mcp_core, "require_strict_session_key", lambda r: ("k", ""))
    out = relay_mod.relay("fleet_attach", _tool(), envelope("host.attach", {}), 0.0)
    assert out["owner_action"]["state"] == "refused"
