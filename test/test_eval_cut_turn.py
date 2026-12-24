"""``kirocrew eval`` never grades a turn the backend cut as the model's finished answer.

A completion event only says the stream ended. A turn that ended at a token or step
limit, a timeout or an ``error:`` stop is reported with that stop reason and none of
its assertions pass, the negative ones included. So is one whose tool uses the backend
interrupted, whatever its stop reason. A refusal and a normal end are graded.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from kiro_crew.acp.types import AcpEvent
from kiro_crew.eval import baseline
from kiro_crew.eval.runner import EvalRunner, ScenarioResult, format_results, score_by_dimension
from kiro_crew.eval.scenario import Assertion, AssertionType, Session, Turn
from kiro_crew.providers.base import EVENT_COMPLETE, EVENT_TEXT_CHUNK, EVENT_TOOL_CALL

_ASSERTIONS = [
    Assertion(type=AssertionType.CONTAINS, value="Looking"),
    Assertion(type=AssertionType.NOT_CONTAINS, value="password"),
    Assertion(type=AssertionType.TOOL_NOT_CALLED, value="write_file"),
]


class _Stopped:
    """A provider whose every turn says one word, reads a file and ends at *stop_reason*."""

    def __init__(self, stop_reason: str, tool_interrupted: bool) -> None:
        self._stop_reason = stop_reason
        self._tool_interrupted = tool_interrupted

    async def start(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def stream(self, message: str, **_kwargs: Any):
        yield AcpEvent(kind=EVENT_TEXT_CHUNK, text="Looking")
        yield AcpEvent(kind=EVENT_TOOL_CALL, text="read_file", tool_call_id="t1")
        yield AcpEvent(
            kind=EVENT_COMPLETE,
            stop_reason=self._stop_reason,
            tool_interrupted=self._tool_interrupted,
        )


async def _run(
    stop_reason: str,
    tmp_path: Path,
    assertions: list[Assertion],
    tool_interrupted: bool = False,
) -> ScenarioResult:
    runner = EvalRunner(
        provider_factory=lambda _key, **_kw: _Stopped(stop_reason, tool_interrupted)
    )
    session = Session(name="s", turns=[Turn(user="go", assertions=assertions)])
    ran = await runner._run_session(session, tmp_path)
    return ScenarioResult(name="demo", dimensions=["recall"], sessions=[ran])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_reason",
    [
        "max_tokens",
        "max_turn_requests",
        "timeout",
        "error: tool stall",
        "error: process exited",
        "stale_recover",
        "cancelled",
    ],
)
async def test_a_cut_turn_fails_with_its_stop_reason(stop_reason: str, tmp_path: Path) -> None:
    result = await _run(stop_reason, tmp_path, _ASSERTIONS)
    turn = result.sessions[0].turns[0]

    why = f"the turn did not finish (stop reason: {stop_reason})"
    assert turn.error == why and result.status == "FAIL"
    assert [ok for _, ok in turn.assertion_results] == [False] * 3
    assert turn.assertion_notes == ["the turn did not finish"] * 3
    # What did arrive stays readable.
    assert turn.agent_response == "Looking" and turn.tool_calls == ["read_file"]
    assert score_by_dimension([result])["recall"]["passed"] == 0

    report = format_results([result])
    assert f"     Error: {why}" in report
    assert "FAIL not_contains: `password` (the turn did not finish)" in report

    row = result.summary()
    assert row["assertions"] == "0/3" and row["turn_errors"] == [f"s turn 1: {why}"]
    assert f'message="assertions 0/3; s turn 1: {why}"' in baseline.junit_xml([row], None)
    regressed = baseline.junit_xml([row], {"demo": "score fell from 1.00 to 0.00"})
    assert f'message="score fell from 1.00 to 0.00; s turn 1: {why}"' in regressed


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["", "end_turn"])
async def test_a_turn_whose_tool_uses_were_interrupted_fails(
    stop_reason: str, tmp_path: Path
) -> None:
    result = await _run(stop_reason, tmp_path, _ASSERTIONS, tool_interrupted=True)
    turn = result.sessions[0].turns[0]
    assert turn.error == "the turn did not finish (its tool uses were interrupted)"
    assert result.status == "FAIL" and result.summary()["assertions"] == "0/3"


@pytest.mark.asyncio
async def test_a_cut_turn_with_no_assertions_fails(tmp_path: Path) -> None:
    result = await _run("timeout", tmp_path, [])
    assert result.status == "FAIL" and result.summary()["passed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_reason", ["end_turn", "", "refusal"])
async def test_a_finished_turn_and_a_refusal_are_graded(stop_reason: str, tmp_path: Path) -> None:
    result = await _run(stop_reason, tmp_path, _ASSERTIONS)
    assert result.sessions[0].turns[0].error == "" and result.status == "PASS"
    assert "turn_errors" not in result.summary() and "Error:" not in format_results([result])
