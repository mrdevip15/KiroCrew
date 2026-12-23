"""Round-4 review fixes: a lost app answer, grants without a routes hook, kept notes."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

from kiro_crew.apps import owner_action_calls as calls
from kiro_crew.apps import owner_actions_sdk as sdk_mod
from kiro_crew.owner_actions import grants, notes
from kiro_crew.owner_actions import requests as flow


def test_an_app_answer_lost_after_sending_reads_unknown_not_refused(monkeypatch) -> None:
    import aiohttp

    class _Session:
        def __init__(self, **_k: Any) -> None:
            pass

        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def post(self, *_a: Any, **_k: Any) -> Any:
            raise aiohttp.ServerDisconnectedError()

    monkeypatch.setattr(aiohttp, "ClientSession", _Session)
    monkeypatch.setattr("kiro_crew.apps.routes._resolve_app_backend_url", lambda a: "http://x")
    monkeypatch.setattr("kiro_crew.apps.routes._get_app_secret", lambda a: "s" * 32)
    status, body = asyncio.run(calls._to_backend("app", "/do", {}))
    assert status == 502 and body["code"] == calls.APP_REPLY_LOST


def test_a_connection_that_was_never_made_stays_a_refusal(monkeypatch) -> None:
    import aiohttp

    class _Session:
        def __init__(self, **_k: Any) -> None:
            pass

        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        def post(self, *_a: Any, **_k: Any) -> Any:
            raise aiohttp.ClientConnectorError(
                SimpleNamespace(ssl=None, host="x", port=1), OSError()
            )

    monkeypatch.setattr(aiohttp, "ClientSession", _Session)
    monkeypatch.setattr("kiro_crew.apps.routes._resolve_app_backend_url", lambda a: "http://x")
    monkeypatch.setattr("kiro_crew.apps.routes._get_app_secret", lambda a: "s" * 32)
    status, body = asyncio.run(calls._to_backend("app", "/do", {}))
    assert status == 502 and body["code"] == calls.APP_ROUTE_UNAVAILABLE


def test_run_now_reads_a_lost_answer_as_unknown() -> None:
    async def run(*_a: Any) -> tuple[int, dict]:
        return 502, {"code": calls.APP_REPLY_LOST, "error": "lost"}

    kind = SimpleNamespace(run=run, secret=False)
    req = SimpleNamespace(id="r1", kind="app.x.do", app="app", actor=lambda via, by: None)
    out = asyncio.run(flow.run_now(SimpleNamespace(), req, "tool", spec=kind))
    assert out["state"] == flow.UNKNOWN and out["code"] == calls.APP_REPLY_LOST


def test_a_late_yes_whose_answer_was_lost_is_told_as_maybe_done_not_failed() -> None:
    from kiro_crew.change_card_owner_action import summary

    req = SimpleNamespace(id="r1", kind="app.x.do", line="Discard wt-1.")
    actor = SimpleNamespace(caller="owner", host_owner=True, via="channel:slack")
    lost = {"state": flow.UNKNOWN, "code": calls.APP_REPLY_LOST}
    told = notes.text_for(req, lost, actor)
    assert "may have been done" in told and "not done" not in told
    said = summary({"kind": "app.x.do"}, "failed", None, "Discard wt-1.", "unknown")
    assert "may have been done" in said and "not done" not in said
    assert "not done" in summary({"kind": "app.x.do"}, "failed", None, "Discard wt-1.")


def test_a_perform_whose_answer_was_lost_is_audited_as_unknown_not_denied(monkeypatch) -> None:
    from kiro_crew.owner_actions import app_kinds

    rows: list = []
    monkeypatch.setattr(app_kinds, "_audit", lambda *a: rows.append(a))

    async def lost(*_a: Any) -> tuple[int, dict]:
        return 502, {"code": calls.APP_REPLY_LOST, "error": "lost"}

    monkeypatch.setattr(calls, "call", lost)
    decl = SimpleNamespace(name="do", route="/do")
    req = SimpleNamespace(id="r1", app="app", args={}, facts={})
    actor = SimpleNamespace(via="card")
    asyncio.run(app_kinds._run(decl)(SimpleNamespace(), req, actor))
    assert rows[-1][3:] == ("failure", calls.APP_REPLY_LOST)


def test_an_app_without_a_routes_hook_still_sees_its_grants(tmp_path, monkeypatch) -> None:
    store = grants.GrantStore(tmp_path / "grants.json")
    monkeypatch.setattr(grants, "shared_store", lambda: store)
    monkeypatch.setattr(store, "live", lambda: [{"id": "g1", "app": "a", "kind": "k"}])
    seen = asyncio.run(sdk_mod.AppOwnerActionsSDK("a", http_app=None).grants())
    assert [g["id"] for g in seen] == ["g1"]


def test_two_chats_keeping_a_restart_note_together_both_keep_theirs(tmp_path, monkeypatch) -> None:
    path = tmp_path / "kept.json"
    monkeypatch.setattr(notes, "_kept_path", lambda: path)
    monkeypatch.setattr(notes, "_kept_key", lambda _p: b"k" * 32)
    real_read = notes._read_kept
    gate = threading.Barrier(2, timeout=1)  # flake-ok: the other writer never comes; end the wait

    def _read(p: Any, key: bytes) -> list:
        recs = real_read(p, key)
        try:
            # Both writers read before either writes, when nothing serializes them.
            gate.wait()
        except threading.BrokenBarrierError:
            pass
        return recs

    monkeypatch.setattr(notes, "_read_kept", _read)
    reqs = [SimpleNamespace(id=f"r{i}", slot_key=f"s{i}", session_key="") for i in range(2)]
    threads = [threading.Thread(target=notes.keep, args=(r, "note")) for r in reqs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    monkeypatch.setattr(notes, "_read_kept", real_read)
    assert sorted(r["request_id"] for r in notes.take_kept()) == ["r0", "r1"]
