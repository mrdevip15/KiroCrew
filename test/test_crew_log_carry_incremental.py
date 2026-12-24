"""A slot's carry continues from warm state and never streams every unit the slot ran under.

Each new unit of a slot carries the slot's folds into itself. A slot that opens a unit on
every fire (a cron slot) retains thousands of closed units, and a carry that costs about
that many reads or jobs fills the writer's lanes: appends such as ``work/recorded`` wait past
the stall limit and the work ledger undoes the write. So a fold with neither a warm cell nor a
savepoint stands the carry down (and is primed in the background), a fold with one reads only the
entries above its watermark, and a unit already closed ``superseded`` is neither re-checked nor
closed again. Each case runs the real emitter and real crew logs on an isolated data home.
"""

from __future__ import annotations

import json
import time

import pytest
from crew_log_drain import assert_drained, settle

from kiro_crew import crew_log as lg
from kiro_crew import session_ledger
from kiro_crew.crew_log import (
    CrewLog,
    eager,
    emit,
    emit_runtime,
    emit_session,
    projection,
    read_budget,
)
from kiro_crew.crew_log import session_tree_projection as stp
from kiro_crew.crew_log import (
    slot_prime,
    store,
)
from kiro_crew.session_ledger import _store_name
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS

SLOT = "chat-incremental"
SLOT_SESSION_KEY = f"dashboard:{SLOT}"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, _floor_monkeypatch):
    _floor_monkeypatch.setenv("KIROCREW_HOME", str(tmp_path / "home"))
    yield


@pytest.fixture
def carrying(monkeypatch):
    """The live emitter with the carry's fold inline and no unit mapped by a session key."""
    monkeypatch.setenv(emit.CREW_LOG_ENV, "1")
    emit.reset_caches()
    stp.reset_for_tests()
    monkeypatch.setattr(emit, "_submit_carry_fold", lambda job: job())
    # The eager folder primes a slot's folds on its own thread whenever an entry lands; that is
    # not the carry, whose reads these cases count.
    monkeypatch.setattr(slot_prime, "schedule", lambda *args, **kwargs: False)
    emit.set_session_key_probe(lambda session_id: None)
    try:
        yield
    finally:
        emit.set_session_key_probe(None)
        settle()
        stp.reset_for_tests()


def _prime() -> None:
    """What the background prime leaves: every carried fold of the slot warm over its units."""
    newest = projection.newest_unit_in_succession(SLOT)
    for name, units in projection.carried_fold_units(SLOT, newest).items():
        projection.fold_slot_warm(name, units, slot=SLOT)


def _open(unit: str, previous: str) -> None:
    emit.on_session_opened(
        unit, agent="kirocrew", slot=SLOT, previous_sid=previous, session_key=SLOT_SESSION_KEY
    )
    assert_drained()


def _record(unit: str, event: str) -> None:
    session_ledger.record_update(SLOT, session_id=unit, goal="ship it", event=event)
    assert_drained()


def _first_unit() -> None:
    emit.on_session_opened("u1", agent="kirocrew", slot=SLOT)
    assert_drained()
    _record("u1", "planned")


def _carried_folds(unit: str) -> set[str]:
    path = lg.crew_log_root(lg.KIND_SESSION) / _store_name(unit) / "log.jsonl"
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return {e["data"]["fold"] for e in entries if e["type"] == "session/carried"}


def _opened_units(count: int) -> str:
    """Open ``u2`` to ``u<count>`` one after the other, each carried from primed folds."""
    previous = "u1"
    for number in range(2, count + 1):
        _prime()
        _open(f"u{number}", previous)
        previous = f"u{number}"
    return previous


def test_a_carry_closes_each_unit_once_not_again_on_every_later_carry(carrying, monkeypatch):
    closes: list[str] = []
    real_close = emit_session._close_superseded

    def counting_close(unit_id, *args, **kwargs):
        closes.append(unit_id)
        return real_close(unit_id, *args, **kwargs)

    monkeypatch.setattr(emit_session, "_close_superseded", counting_close)
    _first_unit()
    _opened_units(5)

    assert closes.count("u1") == 1
    assert closes.count("u2") == 1
    assert closes.count("u3") == 1


def test_a_slot_with_no_previous_carry_stands_down_primes_its_lists_and_carries_on_the_retry(
    carrying, monkeypatch, caplog
):
    reads: list[tuple[str, int]] = []
    real_iter = CrewLog.iter_from

    def counting_iter(self, seq, *args, **kwargs):
        reads.append((self._id, seq))
        return real_iter(self, seq, *args, **kwargs)

    caplog.set_level("INFO", logger="kiro_crew.crew_log.emit")
    emit.set_session_key_probe(None)
    emit.on_session_opened("u1", agent="kirocrew", slot=SLOT)
    previous = "u1"
    for number in range(2, 41):
        emit.on_session_opened(
            f"u{number}",
            agent="kirocrew",
            slot=SLOT,
            previous_sid=previous,
            session_key=SLOT_SESSION_KEY,
        )
        previous = f"u{number}"
    assert_drained()
    emit.set_session_key_probe(lambda session_id: None)
    projection.forget_slot_folds()
    jobs: list = []
    monkeypatch.setattr(emit, "_submit_carry_fold", jobs.append)
    monkeypatch.setattr(CrewLog, "iter_from", counting_iter)

    _open("u41", previous)
    jobs.pop(0)()  # the carry: no unit holds a carry and the lists are long, so it stands down

    assert not _carried_folds("u41")
    # The walk for a previous carry stops at its bound: of the middle units only the last
    # few are read (u1 is the ``worker`` fold's own first unit).
    probed = {unit for unit, _seq in reads} - {"u1"}
    assert probed <= {f"u{n}" for n in range(8, 42)}, sorted(probed)
    assert "have no warm cell, savepoint or previous carry" in caplog.text
    assert len(jobs) == 1, "the stand-down queued no prime"
    jobs.pop(0)()  # the prime: the exact lists the carry asked for, folded once
    assert not _carried_folds("u41")
    jobs.pop(0)()  # the retry for the same unit finds them warm
    assert_drained()

    assert _carried_folds("u41")
    assert _closed_by("u40", "u41")


def _entries_of(unit: str) -> list[dict]:
    path = lg.crew_log_root(lg.KIND_SESSION) / _store_name(unit) / "log.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _closed_at(unit: str) -> "int | None":
    return _entries_of(unit)[-1]["data"].get("carried_at")


def _first_carry_seq(unit: str) -> int:
    return min(e["seq"] for e in _entries_of(unit) if e["type"] == "session/carried")


def _closed_by(unit: str, successor: str) -> bool:
    path = lg.crew_log_root(lg.KIND_SESSION) / _store_name(unit) / "log.jsonl"
    last = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()][-1]
    return last["type"] == "session/closed" and last["data"].get("successor") == successor


def test_a_primed_carry_reads_no_unit_below_its_watermark(carrying, monkeypatch):
    reads: list[tuple[str, int, bool]] = []
    real_iter = CrewLog.iter_from

    def counting_iter(self, seq, *args, **kwargs):
        reads.append((self._id, seq, kwargs.get("resume") is not None))
        return real_iter(self, seq, *args, **kwargs)

    _first_unit()
    previous = _opened_units(5)
    _prime()
    monkeypatch.setattr(CrewLog, "iter_from", counting_iter)
    reads.clear()
    # The crew log's read budget counts the records a pass decodes below the seq it
    # asked for and the folds that started with no position.
    read_budget.reset_for_tests()
    read_budget.mark_gateway_process()
    try:
        _open("u6", previous)
        budget = read_budget.snapshot()
    finally:
        read_budget.reset_for_tests()

    assert _carried_folds("u6")
    assert (budget["over_budget"], budget["cold_over_budget"]) == (0, 0), budget
    # The units after the last savepoint (u5) and the new one (u6) are read from their first
    # record, as a rollover always does; every unit before them is read above its watermark or not
    # at all.
    below = [r for r in reads if r[0] in {"u1", "u2", "u3", "u4"} and not (r[1] > 1 and r[2])]
    assert below == [], below
    assert {unit for unit, seq, _ in reads if seq <= 1} <= {"u5", "u6"}, reads


def test_the_carry_holds_what_a_fold_of_every_unit_holds(carrying):
    _first_unit()
    _prime()
    _open("u2", "u1")
    _record("u2", "built")
    _prime()
    _open("u3", "u2")
    _record("u3", "tested")
    previous = "u3"
    for number in (4, 5):
        _prime()
        _open(f"u{number}", previous)
        previous = f"u{number}"
    projection.forget_slot_folds()
    expected = ["planned", "built", "tested"]

    assert [e["text"] for e in session_ledger.read_state(SLOT)["events"]] == expected
    # Only u5 is left once retention collects the older units: it holds the whole history.
    assert eager.drain(timeout=FALLBACK_TIMEOUT_SECS), "the eager folder never settled"
    assert store.sweep_expired(0, now=time.time() + 60) == (4, 0)
    projection.forget_slot_folds()
    assert [e["text"] for e in session_ledger.read_state(SLOT)["events"]] == expected


def test_a_destroyed_unit_is_not_settled_and_a_superseded_one_is(carrying):
    _first_unit()
    _opened_units(3)
    emit.on_session_opened("d1", agent="kirocrew", slot="chat-destroyed")
    assert_drained()
    emit.on_session_closed("d1", reason="destroyed")
    assert_drained()

    assert emit_session._settled_units(("u1", "u2", "u3", "d1")) == {"u1", "u2"}


# --------------------------------------------------------------------------- #
# The scale guard: a carry's reads and queued jobs do not grow with the unit count
# --------------------------------------------------------------------------- #


def _carry_cost(slot: str, count: int) -> tuple[int, int, int]:
    """(units read, reads, jobs handed to the writer) while the ``count + 1``-th unit of *slot* carries.

    The first *count* units are opened one after the other, each carried from primed folds,
    so every older one is closed ``superseded`` as a cron slot keeps them.
    """
    session_key = f"dashboard:{slot}"
    emit.on_session_opened("%s-s1" % slot, agent="kirocrew", slot=slot)
    assert_drained()
    session_ledger.record_update(slot, session_id=f"{slot}-s1", goal="ship it", event="planned")
    assert_drained()
    previous = f"{slot}-s1"
    for number in range(2, count + 2):
        for name, units in projection.carried_fold_units(
            slot, projection.newest_unit_in_succession(slot)
        ).items():
            projection.fold_slot_warm(name, units, slot=slot)
        unit = f"{slot}-s{number}"
        if number == count + 1:
            break
        emit.on_session_opened(
            unit, agent="kirocrew", slot=slot, previous_sid=previous, session_key=session_key
        )
        assert_drained()
        previous = unit
    reads: list[str] = []
    jobs: list[str] = []
    real_iter, real_hand_over = CrewLog.iter_from, emit_session._hand_over

    def counting_iter(self, seq, *args, **kwargs):
        reads.append(self._id)
        return real_iter(self, seq, *args, **kwargs)

    def counting_hand_over(unit_id, job):
        jobs.append(unit_id)
        return real_hand_over(unit_id, job)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(CrewLog, "iter_from", counting_iter)
        patch.setattr(emit_session, "_hand_over", counting_hand_over)
        emit.on_session_opened(
            unit, agent="kirocrew", slot=slot, previous_sid=previous, session_key=session_key
        )
        assert_drained()
    assert _carried_folds(unit), f"{unit} carried nothing"
    return len(set(reads)), len(reads), len(jobs)


def test_a_carrys_reads_and_queued_jobs_do_not_grow_with_the_units_a_slot_retains(carrying):
    small = _carry_cost("chat-scale-small", 5)
    large = _carry_cost("chat-scale-large", 24)

    # The jobs handed to the writer are the same for 5 units and for 24, and the units read stay
    # a handful; the read count may differ by a few calls the eager folder makes on its own thread.
    assert small[2] == large[2] and large[0] <= 5, (small, large)
    assert large[1] <= small[1] + 8, (small, large)


def _group(unit: str, slot: str, states: dict, blank: list, *, named: bool = True) -> None:
    """Append one carry into *unit* as the writer does: one entry per carried fold."""
    log = CrewLog.open(lg.KIND_SESSION, unit)
    for name in sorted(states):
        data = {
            "fold": name,
            "slot": slot,
            "version": projection.fold_state_version(name),
            "state": json.dumps(states[name]),
        }
        if named:
            data["blank"] = blank
        log.append("session/carried", data, src="gateway")


def _long_slot(slot: str, count: int, *, named: bool = True, late_goal: bool = False) -> str:
    """*count* units of *slot*, all closed ``superseded`` but the newest, which holds the carry.

    Built straight on disk, the way a cron slot keeps them, with one ledger record in the first
    unit. The newest unit's carry holds every fold's state over all of them.
    """
    previous = ""
    for number in range(1, count + 1):
        unit = f"{slot}-s{number}"
        log = CrewLog.create(lg.KIND_SESSION, unit, owner="default", agent="kirocrew", slot=slot)
        opened: dict = {
            "agent": "kirocrew",
            "slot": slot,
            "model": "",
            "cwd": "",
            "owner": "default",
            "resumed": False,
        }
        if previous:
            opened["previous"] = {"sid": previous}
        log.append("session/opened", opened, src="gateway")
        if number == 1:
            log.append(
                "ledger/recorded",
                {"slot": slot, "goal": "ship it", "phase": "design", "event": "planned"},
                src="gateway",
            )
        if previous:
            CrewLog.open(lg.KIND_SESSION, previous).append(
                "session/closed", {"reason": "superseded", "successor": unit}, src="gateway"
            )
        previous = unit
    lists = projection.carried_fold_units(slot, previous)
    states, blank = {}, []
    for name, units in lists.items():
        folded = projection.fold_slot_checkpoints((name,), units, slot=slot)[name].state
        empty = projection.fold_slot_checkpoints((name,), (), slot=slot)[name].state
        if folded == empty:
            blank.append(name)
        else:
            states[name] = folded
    if late_goal:
        # A goal that landed in the unit after the states above were read and before its carry.
        CrewLog.open(lg.KIND_SESSION, previous).append(
            "dashboard/goal_recorded",
            {"goals": [{"text": "ship it"}], "milestones": []},
            src="gateway",
        )
    _group(previous, slot, states, sorted(blank), named=named)
    return previous


def test_a_slot_over_the_unit_cap_carries_from_its_previous_carry_and_closes_its_units(
    carrying, monkeypatch
):
    """More than 512 units: the capped folds' lists lose their oldest unit on every rollover."""
    slot = "chat-over-cap"
    previous = _long_slot(slot, 520)
    reads: list[tuple[str, int]] = []
    real_iter = CrewLog.iter_from

    def counting_iter(self, seq, *args, **kwargs):
        reads.append((self._id, seq))
        return real_iter(self, seq, *args, **kwargs)

    monkeypatch.setattr(CrewLog, "iter_from", counting_iter)
    emit.on_session_opened(
        f"{slot}-next",
        agent="kirocrew",
        slot=slot,
        previous_sid=previous,
        session_key=f"dashboard:{slot}",
    )
    assert_drained()

    assert _carried_folds(f"{slot}-next"), "the carry stood down"
    assert _closed_by(previous, f"{slot}-next")
    assert _closed_at(previous) == _first_carry_seq(f"{slot}-next")
    assert _carried_folds(f"{slot}-next") >= _carried_folds(previous)
    recent = {f"{slot}-s{n}" for n in range(515, 521)}
    # Of the 520 units the carry reads the previous carry's unit, the new one and, for the
    # fold that lists the slot's first unit, that unit.
    assert {unit for unit, _ in reads} <= recent | {f"{slot}-next", f"{slot}-s1"}, sorted(
        {unit for unit, _ in reads}
    )
    reads.clear()
    # The next rollover finds the carry from the seq its close recorded.
    emit.on_session_opened(
        f"{slot}-after",
        agent="kirocrew",
        slot=slot,
        previous_sid=f"{slot}-next",
        session_key=f"dashboard:{slot}",
    )
    assert_drained()
    assert _carried_folds(f"{slot}-after"), "the second carry stood down"
    assert _closed_by(f"{slot}-next", f"{slot}-after")
    assert {unit for unit, _ in reads} <= recent | {
        f"{slot}-next",
        f"{slot}-after",
        f"{slot}-s1",
    }, sorted({unit for unit, _ in reads})


def test_a_legacy_group_that_leaves_a_fold_out_is_primed_once_then_the_slot_carries_incrementally(
    carrying, monkeypatch, caplog
):
    """A group without ``blank`` cannot say a missing fold was blank: no state is assumed."""
    caplog.set_level("INFO", logger="kiro_crew.crew_log.emit")
    slot = "chat-legacy-cap"
    previous = _long_slot(slot, 520, named=False)
    reads: list[tuple[str, int]] = []
    real_iter = CrewLog.iter_from

    def counting_iter(self, seq, *args, **kwargs):
        reads.append((self._id, seq))
        return real_iter(self, seq, *args, **kwargs)

    jobs: list = []
    monkeypatch.setattr(emit, "_submit_carry_fold", jobs.append)
    monkeypatch.setattr(CrewLog, "iter_from", counting_iter)
    key = f"dashboard:{slot}"
    emit.on_session_opened(
        f"{slot}-next", agent="kirocrew", slot=slot, previous_sid=previous, session_key=key
    )
    assert_drained()
    jobs.pop(0)()  # the carry stands down: it will not fold 520 units on the writer's lane

    recent = {f"{slot}-s{n}" for n in range(515, 521)}
    assert {unit for unit, _ in reads} <= recent | {f"{slot}-next", f"{slot}-s1"}
    assert not _carried_folds(f"{slot}-next")
    assert "have no warm cell, savepoint or previous carry" in caplog.text
    while jobs:  # the prime over the exact lists, off the writer, then the retry
        jobs.pop(0)()
    assert_drained()
    assert _carried_folds(f"{slot}-next")
    assert _closed_by(previous, f"{slot}-next")

    reads.clear()
    emit.on_session_opened(
        f"{slot}-after",
        agent="kirocrew",
        slot=slot,
        previous_sid=f"{slot}-next",
        session_key=key,
    )
    assert_drained()
    while jobs:
        jobs.pop(0)()
    assert_drained()
    assert _carried_folds(f"{slot}-after"), "the carry written by the retry is not continued from"
    assert {unit for unit, _ in reads} <= recent | {
        f"{slot}-next",
        f"{slot}-after",
        f"{slot}-s1",
    }, sorted({unit for unit, _ in reads})


def test_a_legacy_group_does_not_hide_a_late_goal_in_an_older_unit(carrying):
    """The group names no blanks, so a fold it lacks may have moved in a unit before it."""
    slot = "chat-legacy-late"
    previous = _long_slot(slot, 3, named=False)
    CrewLog.open(lg.KIND_SESSION, f"{slot}-s1").append(
        "dashboard/goal_recorded",
        {"goals": [{"text": "late goal"}], "milestones": []},
        src="gateway",
    )
    emit.on_session_opened(
        f"{slot}-next",
        agent="kirocrew",
        slot=slot,
        previous_sid=previous,
        session_key=f"dashboard:{slot}",
    )
    assert_drained()

    entries = [e for e in _entries_of(f"{slot}-next") if e["type"] == "session/carried"]
    goal = [e for e in entries if e["data"]["fold"] == "goal"]
    assert goal and "late goal" in goal[0]["data"]["state"]


def test_a_fold_a_later_build_added_is_primed_and_the_carry_lands_on_the_retry(
    carrying, monkeypatch, caplog
):
    caplog.set_level("INFO", logger="kiro_crew.crew_log.emit")
    slot = "chat-new-fold"
    previous = _long_slot(slot, 4)
    # The previous carry names its blanks but not the agentic fold: a fold added after it.
    path = lg.crew_log_root(lg.KIND_SESSION) / _store_name(previous) / "log.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for entry in lines:
        if entry["type"] == "session/carried":
            entry["data"]["blank"] = [n for n in entry["data"]["blank"] if n != "agentic"]
    path.write_text("\n".join(json.dumps(e) for e in lines) + "\n", encoding="utf-8")
    jobs: list = []
    monkeypatch.setattr(emit, "_submit_carry_fold", jobs.append)
    emit.on_session_opened(
        f"{slot}-next",
        agent="kirocrew",
        slot=slot,
        previous_sid=previous,
        session_key=f"dashboard:{slot}",
    )
    assert_drained()

    jobs.pop(0)()
    assert not _carried_folds(f"{slot}-next")
    assert "agentic" in caplog.text
    while jobs:
        jobs.pop(0)()
    assert_drained()

    assert _carried_folds(f"{slot}-next")
    assert _closed_by(previous, f"{slot}-next")


def test_a_fold_that_became_non_blank_while_the_carry_folded_is_carried_not_named_blank(carrying):
    slot = "chat-late-value"
    previous = _long_slot(slot, 3)
    real_write = emit_session._write_carries

    def late_value_then_write(*args, **kwargs):
        # A goal lands in the new unit after the fold read it and before the carry commits.
        emit_runtime._handle(args[0]).append(
            "dashboard/goal_recorded",
            {"goals": [{"text": "ship it"}], "milestones": []},
            src="gateway",
        )
        return real_write(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(emit_session, "_write_carries", late_value_then_write)
        emit.on_session_opened(
            f"{slot}-next",
            agent="kirocrew",
            slot=slot,
            previous_sid=previous,
            session_key=f"dashboard:{slot}",
        )
        assert_drained()

    entries = [e for e in _entries_of(f"{slot}-next") if e["type"] == "session/carried"]
    assert "goal" in {e["data"]["fold"] for e in entries}
    assert all("goal" not in e["data"]["blank"] for e in entries)


def test_a_slot_recovers_from_a_run_of_stood_down_units_by_carrying_from_its_last_carry(carrying):
    slot = "chat-after-a-gap"
    previous = _long_slot(slot, 3)
    emit.set_session_key_probe(None)
    for number in range(1, 13):
        unit = f"{slot}-gap{number}"
        emit.on_session_opened(
            unit,
            agent="kirocrew",
            slot=slot,
            previous_sid=previous,
            session_key=f"dashboard:{slot}",
        )
        previous = unit
    assert_drained()
    emit.set_session_key_probe(lambda session_id: None)

    emit.on_session_opened(
        f"{slot}-next",
        agent="kirocrew",
        slot=slot,
        previous_sid=previous,
        session_key=f"dashboard:{slot}",
    )
    assert_drained()

    assert _carried_folds(f"{slot}-next"), "the carry stood down"
    assert _closed_by(previous, f"{slot}-next")


def test_a_legacy_carry_that_left_out_a_goal_recorded_before_it_does_not_lose_the_goal(carrying):
    slot = "chat-legacy-goal"
    previous = _long_slot(slot, 3, named=False, late_goal=True)
    emit.on_session_opened(
        f"{slot}-next",
        agent="kirocrew",
        slot=slot,
        previous_sid=previous,
        session_key=f"dashboard:{slot}",
    )
    assert_drained()

    entries = [e for e in _entries_of(f"{slot}-next") if e["type"] == "session/carried"]
    assert "goal" in {e["data"]["fold"] for e in entries}


def test_a_late_write_for_a_fold_a_carry_named_blank_is_routed_to_that_carry():
    from kiro_crew.crew_log import late_writes

    raw = json.dumps(
        {
            "type": "session/carried",
            "seq": 5,
            "time": 1,
            "src": "gateway",
            "data": {
                "fold": "status",
                "slot": SLOT,
                "version": 1,
                "state": "{}",
                "blank": ["ledger", "goal"],
            },
        }
    ).encode()

    assert late_writes._carry_keys(raw, SLOT) == {"status", "ledger", "goal"}
