"""A question card's brief: what led here, why the person, what is recommended, what follows.

``ask_question`` takes ``background`` and ``why_you`` (the card's ``brief``), a per
question ``recommended`` and ``recommended_reason``, and a per option ``consequence``.
Pinned here: validation and caps, a recommendation that names no option is dropped,
redaction like the card's other text, the fields through the real open handler to the
``question_card`` frame and the pending read, the legacy POST, the chat-app note, and
that a card with none of them is the frame it always was. Also the ``[OPTIONS:]``
guidance sentence in both smart states, and the chat context the inbox reads.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import pytest
from chat_test_helpers import _make_state

from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard import inbox_context
from kiro_crew.dashboard import interaction_coordinator as coordinator_mod
from kiro_crew.dashboard.state import SlotOrigin
from kiro_crew.validation import validate_ask_brief, validate_ask_user_question

SK = "dashboard:chat-1"
SECRET = "sk-ant-api03-" + "abcdefghijklmnopqrstuvwxyz0123456789"

OLD_QUESTIONS = [
    {
        "question": "Which region?",
        "header": "REGION",
        "options": [{"label": "us-east-1"}, {"label": "eu-west-1", "description": "closer"}],
    }
]


def _briefed(**over: Any) -> dict[str, Any]:
    body = {
        "background": "I was moving the build cache; the old bucket is full.",
        "why_you": "Only you know which region the team pays for.",
        "questions": [
            {
                "question": "Which region?",
                "header": "REGION",
                "recommended": "eu-west-1",
                "recommended_reason": "Your other buckets are there.",
                "options": [
                    {"label": "us-east-1", "consequence": "Builds in Europe slow down."},
                    {"label": "eu-west-1", "consequence": "A new bucket bills from today."},
                ],
            }
        ],
    }
    body.update(over)
    return body


@pytest.fixture
def smart(monkeypatch):
    def _set(on: bool) -> None:
        cfg = KiroCrewConfig()
        cfg.dashboard.smart_notification = on
        monkeypatch.setattr("kiro_crew.config.live.snapshot", lambda: cfg)

    return _set


# ── validation ───────────────────────────────────────────────────────────────


class TestValidation:
    def test_every_field_is_kept(self):
        (q,) = validate_ask_user_question(_briefed())
        assert q["recommended"] == "eu-west-1"
        assert q["recommended_reason"] == "Your other buckets are there."
        assert [o.get("consequence") for o in q["options"]] == [
            "Builds in Europe slow down.",
            "A new bucket bills from today.",
        ]
        assert validate_ask_brief(_briefed()) == {
            "background": "I was moving the build cache; the old bucket is full.",
            "why_you": "Only you know which region the team pays for.",
        }

    def test_a_recommendation_naming_no_option_is_dropped_with_its_reason(self):
        body = _briefed()
        body["questions"][0]["recommended"] = "ap-south-1"
        (q,) = validate_ask_user_question(body)
        assert "recommended" not in q and "recommended_reason" not in q

    def test_a_recommendation_matches_a_label_spacing_and_case_aside(self):
        body = _briefed()
        body["questions"][0]["recommended"] = "  EU-west-1 "
        assert validate_ask_user_question(body)[0]["recommended"] == "eu-west-1"

    def test_each_field_is_left_whole_within_its_bound_and_refused_past_it(self):
        # The cut to the cap is made after redaction (``test_a_secret_straddling_..``).
        body = _briefed(background="b" * 5000, why_you="w" * 1900)
        body["questions"][0]["recommended_reason"] = "r" * 2100
        body["questions"][0]["options"][0]["consequence"] = "c" * 1900
        brief = validate_ask_brief(body)
        (q,) = validate_ask_user_question(body)
        assert (len(brief["background"]), len(brief["why_you"])) == (5000, 1900)
        assert "recommended_reason" not in q
        assert len(q["options"][0]["consequence"]) == 1900
        assert validate_ask_brief(_briefed(background="b" * 6001)).get("background") is None

    def test_non_strings_and_blanks_are_left_out(self):
        assert validate_ask_brief({"background": 3, "why_you": "  "}) == {}
        body = _briefed()
        body["questions"][0]["options"][0]["consequence"] = ["x"]
        assert "consequence" not in validate_ask_user_question(body)[0]["options"][0]

    def test_an_old_shape_validates_as_before(self):
        assert validate_ask_user_question({"questions": OLD_QUESTIONS}) == [
            {
                "question": "Which region?",
                "header": "REGION",
                "options": [
                    {"label": "us-east-1", "description": ""},
                    {"label": "eu-west-1", "description": "closer"},
                ],
                "multiSelect": False,
            }
        ]
        assert validate_ask_brief({"questions": OLD_QUESTIONS}) == {}


# ── through the real open handler ────────────────────────────────────────────


@pytest.fixture
def state(tmp_path, monkeypatch):
    import kiro_crew.dashboard.handlers.ask_question as h

    monkeypatch.setattr("kiro_crew.dashboard.state.config_dir", lambda: tmp_path)
    monkeypatch.setattr(h, "session_key_is_attested", lambda req, sk: sk == SK)
    monkeypatch.setattr(h, "_slot_key_from_session", lambda state, sk: "chat-1")
    monkeypatch.setattr(h, "sel", lambda: MagicMock())
    frames: list[tuple[str, dict]] = []

    async def _deliver(_state, kind, payload):
        frames.append((kind, json.loads(json.dumps(payload))))
        return 1

    monkeypatch.setattr(coordinator_mod, "deliver_to_collaborators", _deliver)
    monkeypatch.setattr(
        coordinator_mod,
        "broadcast_to_collaborators",
        lambda _state, kind, payload: (
            frames.append((kind, json.loads(json.dumps(payload))))
            if kind == "question_card"
            else None
        ),
    )
    st = _make_state(tmp_path)
    st.get_or_create_slot("chat-1", origin=SlotOrigin.USER)
    st.frames = frames
    return st


def _request(st, body: dict, *, internal: bool = True) -> Any:
    claims = {"internal_auth": internal} if internal else {"app": "", "user": "local-app"}
    req = MagicMock()
    req.app = {"state": st}
    req.headers = {"X-Session-Key": SK}
    req.get = lambda k, d=None: claims.get(k, d)
    req.__contains__ = lambda _self, k: k in claims
    req.__getitem__ = lambda _self, k: claims[k]
    req.can_read_body = True
    req.match_info = {}

    async def _json():
        return body

    req.json = _json
    return req


async def _open(st, body: dict) -> dict:
    from kiro_crew.dashboard.handlers.ask_question import api_agent_ask_open

    resp = await api_agent_ask_open(_request(st, body))
    assert resp.status == 200, resp.text
    return st.frames[-1][1]


async def _pending(st) -> list[dict]:
    from kiro_crew.dashboard.handlers.ask_question import api_ask_question_pending

    resp = await api_ask_question_pending(_request(st, {}, internal=False))
    assert resp.status == 200, resp.text
    return json.loads(resp.text)["pending"]


@pytest.mark.asyncio
async def test_the_fields_reach_the_frame_and_the_pending_read(state):
    frame = await _open(state, _briefed())
    assert frame["brief"] == {
        "background": "I was moving the build cache; the old bucket is full.",
        "why_you": "Only you know which region the team pays for.",
    }
    (q,) = frame["questions"]
    assert (q["recommended"], q["recommended_reason"]) == (
        "eu-west-1",
        "Your other buckets are there.",
    )
    assert q["options"][1]["consequence"] == "A new bucket bills from today."
    (card,) = await _pending(state)
    assert card["brief"] == frame["brief"] and card["questions"] == frame["questions"]


@pytest.mark.asyncio
async def test_a_secret_in_the_background_or_a_consequence_is_redacted(state):
    body = _briefed(background=f"token={SECRET} was rotated")
    body["questions"][0]["options"][0]["consequence"] = f"curl -d token={SECRET}"
    body["questions"][0]["recommended_reason"] = f"token={SECRET}"
    frame = await _open(state, body)
    assert SECRET not in json.dumps(frame)
    assert "[REDACTED" in frame["brief"]["background"]
    assert "[REDACTED" in frame["questions"][0]["options"][0]["consequence"]
    assert SECRET not in json.dumps(await _pending(state))


@pytest.mark.asyncio
async def test_a_secret_straddling_each_cap_is_redacted_before_the_cut(state):
    # Each field holds a connection URL whose ``@`` falls past its cap: a cut first
    # leaves ``user:password`` with no delimiter, which the redactor does not read
    # as a credential, and the password would reach the card.
    url = "postgres://admin:hunter2pass@db.example.com/app"

    def straddle(cap: int) -> str:
        return "x" * (cap - url.index("@")) + url

    body = _briefed(background=straddle(1500), why_you=straddle(500))
    body["questions"][0]["options"][0]["consequence"] = straddle(500)
    body["questions"][0]["recommended_reason"] = straddle(500)
    frame = await _open(state, body)
    stub = "hunter2pass"
    for text in (
        frame["brief"]["background"],
        frame["brief"]["why_you"],
        frame["questions"][0]["options"][0]["consequence"],
        frame["questions"][0].get("recommended_reason", ""),
    ):
        assert stub not in text
    assert len(frame["brief"]["background"]) <= 1500
    assert len(frame["brief"]["why_you"]) <= 500
    assert len(frame["questions"][0]["options"][0]["consequence"]) <= 500


@pytest.mark.asyncio
async def test_an_old_shape_call_produces_the_frame_it_always_did(state):
    frame = await _open(state, {"questions": OLD_QUESTIONS})
    expected = {
        "ask_id": frame["ask_id"],
        "slot": "chat-1",
        "questions": [
            {
                "question": "Which region?",
                "header": "REGION",
                "options": [
                    {"label": "us-east-1", "description": ""},
                    {"label": "eu-west-1", "description": "closer"},
                ],
                "multiSelect": False,
            }
        ],
        "ts": frame["ts"],
    }
    assert json.dumps(frame) == json.dumps(expected)
    (card,) = await _pending(state)
    assert "brief" not in card


@pytest.mark.asyncio
async def test_the_legacy_post_carries_the_brief(state, monkeypatch):
    from kiro_crew.dashboard.handlers.ask_question import api_ask_question

    monkeypatch.setattr(
        "kiro_crew.dashboard.handlers.ask_question._slot_key_from_session",
        lambda state, sk: "chat-1",
    )
    req = _request(state, {"session_key": SK, "timeout_secs": 15, **_briefed()}, internal=False)
    task = asyncio.ensure_future(api_ask_question(req))
    for _ in range(200):
        if state.frames:
            break
        await asyncio.sleep(0)
    frame = state.frames[-1][1]
    assert frame["brief"]["why_you"] == "Only you know which region the team pays for."
    assert frame["questions"][0]["recommended"] == "eu-west-1"
    state.resolve_question(frame["ask_id"], {"Which region?": "eu-west-1"})
    assert (await asyncio.wait_for(task, 30)).status == 200


def test_the_chat_app_note_carries_the_brief_and_the_recommendation():
    from kiro_crew.notifications.bridge_question_note import BRIEF_MAX, brief_lines

    (q,) = validate_ask_user_question(_briefed())
    lines = brief_lines({"background": "x" * 900, "why_you": "Only you know."}, q)
    assert sum(map(len, lines)) == BRIEF_MAX and lines[0].endswith("…")
    assert lines[1:] == [
        "Why you: Only you know.",
        "Recommended: eu-west-1 (Your other buckets are there.)",
    ]
    assert brief_lines(None, validate_ask_user_question({"questions": OLD_QUESTIONS})[0]) == []


@pytest.mark.parametrize("mark", ["@", "<!"])
def test_the_brief_counts_what_the_display_pass_adds(mark):
    """Each mention mark is sent with one character more than it is written with."""
    from kiro_crew.messaging.renderer import display_safe_for
    from kiro_crew.messaging.transport import TransportCapabilities
    from kiro_crew.notifications.bridge_question_note import BRIEF_MAX, brief_lines, brief_room

    lines = brief_lines({"background": f"{mark}a " * 700, "why_you": f"{mark}b " * 60}, None)
    shown = display_safe_for("".join(lines), TransportCapabilities(mention_grammars=("discord",)))
    assert len(lines) == 2 and lines[0].endswith("…")
    assert BRIEF_MAX - 2 <= len(shown) <= BRIEF_MAX
    assert brief_room("t", "/u", mark * 700, []) < brief_room("t", "/u", "x" * len(mark) * 700, [])


def test_a_brief_text_past_its_limit_ends_in_an_ellipsis():
    from kiro_crew.validation import brief_text_cut

    assert brief_text_cut("w" * 500, 500) == "w" * 500
    assert brief_text_cut("w" * 501, 500) == "w" * 499 + "…"


def test_the_longest_brief_leaves_a_discord_note_its_reply_prompt():
    """A note too long for one message is sent with no way to answer it by reply."""
    from kiro_crew.notifications import bridge_transport
    from kiro_crew.notifications.bridge_question_note import brief_lines

    brief = {"background": "b" * 1500, "why_you": "w" * 500}
    question = {"recommended": "Yes", "recommended_reason": "r" * 500}
    body = "\n\n".join(["q" * 500, *brief_lines(brief, question)])
    head = bridge_transport.render_transport_text(
        {"title": "Question waiting in Release", "body": body, "url": "/chat?sid=chat-1"}
    )
    text = bridge_transport.render_reply_text(
        head, "1. Yes · 2. No", "discord", bridge_transport.QUESTION_PROMPT, whole=True
    )
    assert text.endswith(bridge_transport.QUESTION_PROMPT)
    assert "Why you: " + "w" * 500 in text


# ── the [OPTIONS:] guidance ──────────────────────────────────────────────────


def _guidance(monkeypatch) -> str:
    from kiro_crew import context as ctx
    from kiro_crew.context_assembly.turn import interactive_guidance

    monkeypatch.setattr(ctx, "has_dashboard_surface", lambda _sk: False)
    return interactive_guidance(
        interactive=True, session_key="slack:C1", agent=None, minimal_context=True
    )[0]


def test_the_options_guidance_asks_for_the_brief_only_with_smart_notification_on(
    smart, monkeypatch
):
    """The relation, not a copy of today's paragraph: with the setting on, the brief
    sentence is added inside the same paragraph, and with it off it is absent."""
    from kiro_crew.context_assembly.turn import OPTIONS_BRIEF_SENTENCE

    smart(False)
    off = _guidance(monkeypatch)
    assert OPTIONS_BRIEF_SENTENCE not in off and "[OPTIONS:" in off
    smart(True)
    on = _guidance(monkeypatch)
    assert on == off[:-1] + OPTIONS_BRIEF_SENTENCE + ")"
    for words in ("why the person is needed", "recommend", "leads to later"):
        assert words in on


# ── the chat context ─────────────────────────────────────────────────────────


def _row(role: str, content: str, **meta: Any) -> dict:
    return {"role": role, "content": content, "ts": "2026-12-20T10:00:00", "meta": meta}


class TestContextFromRows:
    def test_the_newest_request_and_reply_are_picked_and_the_tag_is_stripped(self):
        rows = [
            _row("user", "old ask"),
            _row("assistant", "old reply"),
            _row("user", "Move the build cache"),
            _row("tool", "ran ls"),
            _row("assistant", "Done half of it.\n\nPick a region.\n[OPTIONS: us | eu]"),
        ]
        out = inbox_context.context_from_rows(rows)
        assert out == {
            "request": {"text": "Move the build cache", "truncated": False},
            "last_reply": {"text": "Done half of it.\n\nPick a region.", "truncated": False},
        }

    def test_a_long_text_is_cut_and_flagged(self):
        rows = [_row("user", "u" * 5000), _row("assistant", "a" * 9000)]
        out = inbox_context.context_from_rows(rows)
        assert out["request"]["truncated"] is True
        assert len(out["request"]["text"]) == inbox_context.REQUEST_MAX
        assert len(out["last_reply"]["text"]) == inbox_context.REPLY_MAX
        longer = inbox_context.context_from_rows(rows, reply_max=inbox_context.CHOICE_REPLY_MAX)
        assert len(longer["last_reply"]["text"]) == inbox_context.CHOICE_REPLY_MAX

    def test_a_secret_is_redacted(self):
        out = inbox_context.context_from_rows([_row("user", f"use token={SECRET}")])
        assert SECRET not in out["request"]["text"]

    def test_a_reply_that_is_only_its_options_line_borrows_no_older_reply(self):
        rows = [
            _row("user", "Ship it?"),
            _row("assistant", "An older answer about something else."),
            _row("user", "And now?"),
            _row("assistant", "[OPTIONS: Yes | No]"),
        ]
        context = inbox_context.context_from_rows(rows)
        assert "last_reply" not in context
        assert context["request"]["text"] == "And now?"

    def test_a_choice_is_briefed_only_by_the_reply_it_offers(self):
        offered = {**_row("assistant", "Pick a colour\n[OPTIONS: Red | Green]"), "ts": "t1"}
        newer = {**_row("assistant", "A reply that landed after the list was read."), "ts": "t2"}
        rows = [_row("user", "Paint it"), offered, newer]
        # The choice names t1; the newest reply is t2: no other reply's text is its brief.
        assert "last_reply" not in inbox_context.context_from_rows(rows, reply_ts="t1")
        named = inbox_context.context_from_rows(rows[:2], reply_ts="t1")
        assert named["last_reply"]["text"] == "Pick a colour"

    def test_no_rows_give_no_context(self):
        assert inbox_context.context_from_rows([]) == {}
        assert inbox_context.context_from_rows([_row("tool", "x")]) == {}


class TestIntent:
    def test_the_newest_live_intent_is_picked(self):
        payload = {
            "intents": [
                {"title": "Dropped", "status": "abandoned", "last_touched_turn": 9},
                {
                    "title": "Move cache",
                    "initial_intent": "The bucket is full",
                    "progress": ["half moved"],
                    "status": "active",
                    "last_touched_turn": 5,
                },
                {"title": "Older", "status": "active", "last_touched_turn": 2},
            ]
        }
        assert inbox_context.newest_live_intent(payload) == {
            "title": {"text": "Move cache", "truncated": False},
            "initial_intent": {"text": "The bucket is full", "truncated": False},
            "progress": {"text": "half moved", "truncated": False},
        }
        assert inbox_context.newest_live_intent({"intents": []}) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enabled", "stale", "shown"),
        [(True, False, True), (True, True, False), (False, False, False)],
        ids=["current", "stale", "feature-off"],
    )
    async def test_the_intent_appears_only_when_current(
        self, tmp_path, monkeypatch, enabled, stale, shown
    ):
        cfg = KiroCrewConfig()
        cfg.session_summary.enabled = enabled
        monkeypatch.setattr("kiro_crew.config.live.snapshot", lambda: cfg)
        payload = {"intents": [{"title": "Move cache", "status": "active"}]}
        reads: list[Any] = []

        async def _read(log, slot):
            reads.append(slot)
            return payload, stale

        monkeypatch.setattr("kiro_crew.dashboard.chat_summary.read_cached_intent_summary", _read)
        st = _make_state(tmp_path)
        slot = st.get_or_create_slot("chat-9", origin=SlotOrigin.USER)
        slot.append("user", "Move the build cache", "msg msg-u")
        out = await inbox_context.slot_context(st, slot)
        assert out is not None and out["request"]["text"] == "Move the build cache"
        assert ("intent" in out) is shown
        assert len(reads) == (1 if enabled else 0)

    @pytest.mark.asyncio
    async def test_a_slot_with_no_transcript_gives_no_context(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kiro_crew.config.live.snapshot", lambda: None)
        st = _make_state(tmp_path)
        slot = st.get_or_create_slot("chat-empty", origin=SlotOrigin.USER)
        assert await inbox_context.slot_context(st, slot) is None


@pytest.mark.parametrize("briefed", [True, False], ids=["briefed", "old-shape"])
def test_the_tool_sends_the_brief_with_the_questions(monkeypatch, briefed):
    import kiro_crew.mcp_core as mcp_core
    import kiro_crew.mcp_tools.control as control

    monkeypatch.setattr(mcp_core, "_resolve_session_key_strict", lambda: SK)
    monkeypatch.setattr(control, "has_dashboard_surface", lambda sk: True)
    posts: list[tuple[str, dict]] = []

    def _post(path, body=None, **_kw):
        posts.append((path, json.loads(json.dumps(body or {}))))
        return {"ask_id": "", "clients": 0}

    monkeypatch.setattr(mcp_core, "_post", _post)
    args = _briefed() if briefed else {"questions": OLD_QUESTIONS}
    result = mcp_core._call_tool_inner("ask_question", args)
    assert isinstance(result, str) and "no dashboard window" in result
    ((path, body),) = posts
    assert path == "/api/agent-ask/open"
    if briefed:
        assert body["background"].startswith("I was moving")
        assert body["why_you"].startswith("Only you know")
        assert body["questions"][0]["recommended"] == "eu-west-1"
    else:
        assert sorted(body) == ["ask_id", "questions"]


# ── the tool's advertisement ────────────────────────────────────────────────


def _ask_descriptor() -> dict[str, Any]:
    from kiro_crew.mcp_tools.control_parts.schemas import schemas

    (descriptor,) = [d for d in schemas() if d["name"] == "ask_question"]
    return descriptor


def _brief_names(descriptor: dict[str, Any]) -> set[str]:
    props = descriptor["inputSchema"]["properties"]
    question = props["questions"]["items"]["properties"]
    option = question["options"]["items"]["properties"]
    return (set(props) | set(question) | set(option)) & {
        "background",
        "why_you",
        "recommended",
        "recommended_reason",
        "consequence",
    }


@pytest.fixture
def smart_tools(monkeypatch):
    """The setting as the tool list reads it: the config file, fresh per build."""

    def _set(on: bool) -> None:
        cfg = KiroCrewConfig()
        cfg.dashboard.smart_notification = on
        monkeypatch.setattr(KiroCrewConfig, "load", classmethod(lambda cls, *a, **k: cfg))

    return _set


def test_the_tool_asks_for_no_brief_with_smart_notification_off(smart_tools):
    from kiro_crew.mcp_tools.control_parts.schemas import _ASK_BRIEF_SENTENCE

    smart_tools(False)
    descriptor = _ask_descriptor()
    assert _ASK_BRIEF_SENTENCE not in descriptor["description"]
    assert "notification center" not in descriptor["description"]
    assert _brief_names(descriptor) == set()


def test_the_tool_asks_for_the_brief_with_smart_notification_on(smart_tools):
    from kiro_crew.mcp_tools.control_parts.schemas import _ASK_BRIEF_SENTENCE

    smart_tools(True)
    descriptor = _ask_descriptor()
    assert _ASK_BRIEF_SENTENCE in descriptor["description"]
    assert descriptor["description"].count(_ASK_BRIEF_SENTENCE) == 1
    assert _brief_names(descriptor) == {
        "background",
        "why_you",
        "recommended",
        "recommended_reason",
        "consequence",
    }


@pytest.mark.parametrize("on", [False, True])
def test_the_notification_tool_says_what_is_shown_only_with_smart_notification_on(smart_tools, on):
    from kiro_crew.mcp_tools.catalog.messaging import _SMART_PRIORITY_SENTENCE, schemas

    smart_tools(on)
    tool = next(d for d in schemas() if d["name"] == "send_notification")
    text = tool["inputSchema"]["properties"]["priority"]["description"]
    assert text.endswith(_SMART_PRIORITY_SENTENCE) is on
    names = [d["name"] for d in schemas(names_only=True)]
    assert names == [d["name"] for d in schemas()]


def test_a_secret_in_the_summary_intent_is_redacted():
    """The intent is model-written: it is redacted like the chat texts before it is cut."""
    from kiro_crew.dashboard.inbox_context import newest_live_intent

    got = newest_live_intent(
        {"intents": [{"title": f"use token={SECRET}", "progress": "ok", "last_touched_turn": 1}]}
    )
    assert got is not None
    assert SECRET not in str(got)
