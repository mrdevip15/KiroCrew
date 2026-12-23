"""A request whose arguments are present but not an object is refused, not read as none."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from kiro_crew.owner_actions import callers
from kiro_crew.owner_actions import requests as flow
from kiro_crew.owner_actions.request_kinds import BadRequest

OWNER = callers.AskingChat(callers.OWNER_CHAT, "dashboard:s1", "s1")


@pytest.fixture()
def spec(monkeypatch) -> list[Any]:
    cleaned: list[Any] = []

    async def resolve(state: Any, args: dict, app: str) -> dict:
        raise BadRequest("facts_missing", "stop here")

    fake = SimpleNamespace(clean=lambda a: cleaned.append(a) or a, resolve=resolve)

    async def spec_of(app: str, kind: str) -> Any:
        return fake

    monkeypatch.setattr(flow, "spec_of", spec_of)
    monkeypatch.setattr(flow, "_declared_kinds", lambda app: frozenset({"x.do"}))
    return cleaned


def _handle(args: Any) -> dict:
    return asyncio.run(
        flow.handle(
            SimpleNamespace(), app="a", tool="t", kind="x.do", args=args, chat=OWNER, wait_secs=0
        )
    )


@pytest.mark.parametrize("args", [["x"], "x", 3])
def test_present_args_that_are_not_an_object_are_refused(spec, args) -> None:
    out = _handle(args)
    assert out["state"] == flow.REFUSED and out["code"] == flow.INVALID_ARGUMENT
    assert spec == []


def test_omitted_args_read_as_none(spec) -> None:
    assert _handle(None)["code"] == "facts_missing"
    assert spec == [{}]
