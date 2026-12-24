"""The duplex voice seam: registry, owner's choice, the socket and its gate, the fall back.

A fake provider, told per sentence what to say, runs behind the real route.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
from teammate_caller import enable_teammates, publish_teammate

from kiro_crew import speech_providers
from kiro_crew.computer_use.desktop_agent import voice_choice
from kiro_crew.config import loader_locations
from kiro_crew.dashboard import duplex_voice
from kiro_crew.dashboard.handlers import computer_use_desktop_agent as panel
from kiro_crew.dashboard.handlers import desktop_agent_voice as mod
from kiro_crew.platform.context import PlatformCompositionError
from kiro_crew.platform.defaults import DefaultSpeechProviderRegistry
from kiro_crew.platform.interfaces import (
    Ended,
    ProviderStatus,
    Speech,
    SpeechEnd,
    Transcript,
    UtteranceEnd,
)
from kiro_crew.testing.synthetic_credentials import SAMPLE_SLACK_BOT_TOKEN
from kiro_crew.testing.wait import FALLBACK_TIMEOUT_SECS, async_wait_until

Patch = pytest.MonkeyPatch
OWNER = "owner-subject"
VOICE = f"{panel.PATH}/voice"
CHOICE = f"{panel.PATH}/voice-provider"
PCM = b"\x01\x00" * 240
B64 = base64.b64encode(duplex_voice._wav(PCM, 24000)).decode()


async def _frame(ws: Any, *, sentences: bool = False) -> Any:
    """The next frame; the cleaned sentence each ``say`` is answered with only when asked."""
    while True:
        frame = await ws.receive_json(timeout=FALLBACK_TIMEOUT_SECS)
        if sentences or frame["type"] != "sentence":
            return frame


async def _closed(ws: Any) -> bool:
    return (await ws.receive(timeout=FALLBACK_TIMEOUT_SECS)).type == web.WSMsgType.CLOSE


async def _say(ws: Any, say_id: str, text: str) -> None:
    await ws.send_json({"type": "say", "id": say_id, "text": text})


class _Session:
    def __init__(self, provider: "_Acme") -> None:
        self.provider = provider
        self.audio: list[bytes] = []
        self.said: list[tuple[str, str]] = []
        self.interrupts = 0
        self.closed = 0
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    async def start(self) -> str | None:
        await self.provider.may_start.wait()
        return self.provider.problem

    async def send_audio(self, pcm: bytes) -> bool:
        self.audio.append(pcm)
        return self.provider.takes_audio

    async def say(self, say_id: str, text: str) -> None:
        self.said.append((say_id, text))
        reading = self.provider.readings.get(text, text)
        if reading is not None:
            self.speak(say_id, reading)
            self.push(SpeechEnd(say_id))

    async def interrupt(self) -> None:
        self.interrupts += 1

    def speak(self, say_id: str, text: str, pcm: bytes = PCM) -> None:
        self.push(Speech(say_id, text, pcm, 24000))

    def push(self, event: Any) -> None:
        self.queue.put_nowait(event)

    async def events(self) -> Any:
        while (event := await self.queue.get()) is not None:
            yield event

    async def end_audio(self) -> None:
        for event in self.provider.last_words:
            self.push(event)

    async def close(self) -> None:
        self.closed += 1
        await self.provider.may_close.wait()


class _Acme:
    name = "acme-live"
    ends_utterances = True
    computer_use_on = True

    def __init__(self) -> None:
        self.problem: str | None = None
        self.takes_audio = True
        #: What comes once the microphone ended; ``None`` in it ends the events.
        self.last_words: list[Any] = [None]
        self.may_start, self.may_close = asyncio.Event(), asyncio.Event()
        self.may_start.set()
        self.may_close.set()
        #: What it says for a sentence; ``None`` is silence. Missing reads it as written.
        self.readings: dict[str, str | None] = {}
        self.sessions: list[_Session] = []

    async def check(self, _config: Any) -> ProviderStatus:
        return ProviderStatus(True, label="Acme Live")

    def open_session(self, _config: Any) -> _Session:
        self.sessions.append(_Session(self))
        return self.sessions[-1]


class _Registry(DefaultSpeechProviderRegistry):
    def __init__(self, *providers: Any) -> None:
        self.providers = providers

    def duplex_providers(self) -> tuple[Any, ...]:
        return self.providers


class _Gw:
    """The routes on one app, with who calls them and what is audited."""

    def __init__(self) -> None:
        self.who = "owner"
        self.macos = True
        self.audits: list[tuple[str, str]] = []
        self.client: TestClient = None  # type: ignore[assignment]

    def app(self) -> web.Application:
        @web.middleware
        async def claims(request: web.Request, handler: Any) -> web.StreamResponse:
            if self.who == "teammate":
                publish_teammate(request)
            elif self.who != "anon":
                user = {"app": "app:x", "other": "slack:U0123"}.get(self.who, OWNER)
                request["app"], request["user"] = ("x" if self.who == "app" else ""), user
                request["is_dashboard_user"] = self.who != "app"
                request["internal_auth"] = self.who == "internal"
            return await handler(request)

        app = web.Application(middlewares=[claims])
        app["state"] = SimpleNamespace(owner_id=OWNER, _slots={})
        app["allowed_origins"] = {"http://crew.test"}
        app.router.add_get(VOICE, mod.api_desktop_agent_voice)
        app.router.add_get(CHOICE, mod.api_voice_provider_get)
        app.router.add_put(CHOICE, mod.api_voice_provider_put)
        panel.bind_desktop_agent(app, is_macos=lambda: self.macos)
        return app

    async def refusal(self, **headers: str) -> int:
        """The status the socket is refused with."""
        with pytest.raises(WSServerHandshakeError) as refused:
            await self.client.ws_connect(VOICE, headers=headers)
        return refused.value.status

    async def open(self) -> Any:
        ws = await self.client.ws_connect(VOICE)
        assert await _frame(ws) == {"type": "ready", "max_duration_ms": 300_000}
        return ws


@pytest.fixture
def provider(monkeypatch: Patch, tmp_path: Any) -> _Acme:
    acme = _Acme()
    monkeypatch.setenv("KIROCREW_HOME", str(tmp_path))
    monkeypatch.setattr(speech_providers, "_installed_speech", lambda: _Registry(acme))
    monkeypatch.setattr(panel, "preview_on", lambda: True)

    def facts() -> panel.Facts:
        picked = panel.duplex_voice_picked() is not None
        return panel.Facts(acme.computer_use_on, preview=panel.preview_on(), duplex_voice=picked)

    monkeypatch.setattr(panel, "read_facts", facts)
    voice_choice.choose(acme.name)
    return acme


@pytest_asyncio.fixture
async def gateway(provider: _Acme, monkeypatch: Patch) -> Any:
    gw = _Gw()
    log = SimpleNamespace(
        log_api_access=lambda **kw: gw.audits.append((kw["operation"], kw["outcome"]))
    )
    monkeypatch.setattr("kiro_crew.dashboard.handlers.sel", lambda: log)
    async with TestClient(TestServer(gw.app())) as client:
        gw.client = client
        yield gw


async def _said(ws: Any, say_id: str) -> tuple[list[str], str]:
    """The audio frames for *say_id* and how it ended. Nothing else may come."""
    audio: list[str] = []
    while True:
        frame = await _frame(ws)
        assert frame["id"] == say_id
        if frame["type"] == "said":
            return audio, frame["reason"]
        audio.append(frame["audio"])


async def _asked(ws: Any, session: _Session, *sentences: str) -> None:
    """Ask for each sentence, ids "a", "b" and on, of a provider that stays silent on the
    first, and wait until the frames were read."""
    session.provider.readings[sentences[0]] = None
    for say_id, text in zip("abc", sentences):
        await ws.send_json({"type": "say", "id": say_id, "text": text})
    await ws.send_bytes(PCM)
    await async_wait_until(lambda: session.audio, describe=lambda: "the PCM frame to arrive")


# ── who may open it ──


@pytest.mark.parametrize("who", ["anon", "app", "internal", "other", "teammate"])
@pytest.mark.asyncio
async def test_only_the_owner_opens_it_or_picks_the_provider(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch, who: str
) -> None:
    enable_teammates(monkeypatch)
    gateway.who = who
    assert await gateway.refusal() == 403
    assert (await gateway.client.get(CHOICE)).status == 403
    assert (await gateway.client.put(CHOICE, json={"provider": ""})).status == 403
    assert voice_choice.chosen() == provider.name
    assert provider.sessions == []


@pytest.mark.asyncio
async def test_another_origin_is_refused_and_the_dashboards_own_is_not(gateway: _Gw) -> None:
    assert await gateway.refusal(Origin="http://evil.test") == 403
    assert gateway.audits == [(panel.OP_VOICE, "denied")]
    ws = await gateway.client.ws_connect(VOICE, headers={"Origin": "http://crew.test"})
    assert (await _frame(ws))["type"] == "ready"
    await ws.close()


@pytest.mark.asyncio
async def test_it_needs_macos_the_preview_computer_use_and_a_choice(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    gateway.macos = False
    assert await gateway.refusal() == 404
    gateway.macos = True
    with monkeypatch.context() as m:
        m.setattr(panel, "preview_on", lambda: False)
        assert await gateway.refusal() == 409
    agent = panel.desktop_agent_for(gateway.client.app)
    with monkeypatch.context() as m:
        m.setattr(agent, "read_facts", lambda: panel.Facts(computer_use_on=False))
        assert await gateway.refusal() == 409
    voice_choice.choose("")
    assert await gateway.refusal() == 409
    voice_choice.choose("gone-provider")
    assert await gateway.refusal() == 409
    assert provider.sessions == [] and mod._open == set()


@pytest.mark.asyncio
async def test_a_third_session_waits(gateway: _Gw) -> None:
    first, second = await gateway.open(), await gateway.open()
    assert await gateway.refusal() == 503
    await first.close()
    await second.close()


# ── the owner's choice ──


@pytest.mark.asyncio
async def test_the_owner_picks_by_name_and_a_change_ends_the_open_session(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    body = await (await gateway.client.get(CHOICE)).json()
    assert body["chosen"] == provider.name
    assert [(p["name"], p["label"], p["available"]) for p in body["providers"]] == [
        (provider.name, "Acme Live", True)
    ]
    assert (await gateway.client.put(CHOICE, json={"provider": "nobody"})).status == 400
    agent = panel.desktop_agent_for(gateway.client.app)
    pushed: list[bool] = []
    monkeypatch.setattr(agent, "schedule_push", lambda: pushed.append(True))
    assert (await agent.payload())["duplex_voice"] is True
    assert panel.duplex_voice_picked() is provider
    ws = await gateway.open()
    assert (await (await gateway.client.put(CHOICE, json={"provider": ""})).json())["chosen"] == ""
    assert (await _frame(ws))["code"] == duplex_voice.CODE_REVOKED
    assert await _closed(ws)
    assert provider.sessions[0].closed == 1
    assert pushed == [True] and panel.duplex_voice_picked() is None


@pytest.mark.asyncio
async def test_with_the_preview_off_a_provider_can_be_dropped_but_not_picked(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    monkeypatch.setattr(panel, "preview_on", lambda: False)
    assert (await gateway.client.put(CHOICE, json={"provider": provider.name})).status == 409
    assert (await gateway.client.put(CHOICE, json={"provider": ""})).status == 200


@pytest.mark.parametrize("gone", ["preview", "computer use, by policy", "choice"])
@pytest.mark.asyncio
async def test_a_grant_that_goes_ends_the_open_session(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch, gone: str
) -> None:
    monkeypatch.setattr(mod, "GRANT_CHECK_SECS", 0)
    ws = await gateway.open()
    if gone == "preview":
        monkeypatch.setattr(panel, "preview_on", lambda: False)
    elif gone == "choice":
        voice_choice.choose("")
    else:
        provider.computer_use_on = False
    assert (await _frame(ws))["code"] == duplex_voice.CODE_REVOKED
    await ws.close()


@pytest.mark.asyncio
async def test_a_grant_that_goes_during_the_start_ends_it_before_ready(
    gateway: _Gw, provider: _Acme
) -> None:
    """The page keeps its microphone's audio until ``ready``, so none of it is lost."""
    provider.may_start.clear()
    ws = await gateway.client.ws_connect(VOICE)
    await async_wait_until(lambda: provider.sessions, describe=lambda: "the session to start")
    panel.computer_use_turned_off()
    assert (await _frame(ws))["code"] == duplex_voice.CODE_REVOKED
    assert await _closed(ws)
    assert provider.sessions[0].closed == 1


@pytest.mark.asyncio
async def test_a_choice_of_another_provider_ends_this_ones_session(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    """Also when the record was changed by hand, with no request to the gateway."""
    other = _Acme()
    other.name = "other-live"
    monkeypatch.setattr(speech_providers, "_installed_speech", lambda: _Registry(provider, other))
    monkeypatch.setattr(mod, "GRANT_CHECK_SECS", 0)
    ws = await gateway.open()
    voice_choice.choose(other.name)
    assert (await _frame(ws))["code"] == duplex_voice.CODE_REVOKED
    await ws.close()


@pytest.mark.asyncio
async def test_a_save_that_failed_ends_nothing(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    def full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    ws = await gateway.open()
    monkeypatch.setattr(voice_choice, "rewrite_in_place", full)
    assert (await gateway.client.put(CHOICE, json={"provider": ""})).status == 500
    provider.sessions[0].push(Transcript("still here", True))
    assert (await _frame(ws))["text"] == "still here"
    await ws.close()


@pytest.mark.asyncio
async def test_the_owner_turning_computer_use_off_ends_it_at_once(gateway: _Gw) -> None:
    ws = await gateway.open()
    panel.computer_use_turned_off()
    assert (await _frame(ws))["code"] == duplex_voice.CODE_REVOKED
    await ws.close()


def test_two_writers_never_mix_their_records(provider: _Acme, monkeypatch: Patch) -> None:
    """The second rewrite starts only once the first one is whole."""
    inside: list[int] = []
    rewrite = voice_choice.rewrite_in_place

    def slow(*args: Any, **kwargs: Any) -> None:
        inside.append(1)
        assert len(inside) == 1
        other.start()
        other.join(0.05)  # it waits for the lock, so it is still going  # flake-ok: no verdict
        rewrite(*args, **kwargs)
        inside.clear()
        monkeypatch.setattr(voice_choice, "rewrite_in_place", rewrite)

    other = threading.Thread(target=voice_choice.choose, args=("",))
    monkeypatch.setattr(voice_choice, "rewrite_in_place", slow)
    voice_choice.choose(provider.name)
    other.join(FALLBACK_TIMEOUT_SECS)
    assert voice_choice.chosen() == "" and inside == []


@pytest.mark.asyncio
async def test_an_edition_without_one_offers_nothing(gateway: _Gw, monkeypatch: Patch) -> None:
    monkeypatch.setattr(speech_providers, "_installed_speech", DefaultSpeechProviderRegistry)
    body = await (await gateway.client.get(CHOICE)).json()
    assert body == {"chosen": "", "providers": []}


@pytest.mark.parametrize("raw", ["", "{", "[]", '{"provider": 1}'])
def test_an_unreadable_choice_is_no_choice(provider: _Acme, raw: str) -> None:
    loader_locations.duplex_voice_choice_path().write_text(raw, encoding="utf-8")
    assert voice_choice.chosen() == ""


def test_the_agent_can_not_write_the_choice() -> None:
    from kiro_crew import sandbox
    from kiro_crew.security.paths import is_sensitive_path

    leaf = "duplex_voice_choice.json"
    assert leaf in sandbox._CREW_READONLY_LEAVES
    assert leaf in sandbox._CREW_PRECREATE_READONLY_FILE_LEAVES
    assert is_sensitive_path(f"~/.kiro/crew/{leaf}") is True


@pytest.mark.parametrize("names", [("off",), ("Acme",), ("a", "a"), ("",)])
def test_boot_refuses_a_bad_duplex_name(names: tuple[str, ...]) -> None:
    registry = _Registry(*(SimpleNamespace(name=n) for n in names))
    with pytest.raises(PlatformCompositionError):
        speech_providers.validate_speech_registry(registry)


# ── a turn ──


@pytest.mark.asyncio
async def test_one_turn(gateway: _Gw, provider: _Acme) -> None:
    ws = await gateway.open()
    (session,) = provider.sessions
    await ws.send_bytes(PCM)
    session.push(Transcript("what is", False))
    session.push(Transcript("", False))
    session.push(Transcript(" what is left? ", True))
    session.push(UtteranceEnd())
    assert await _frame(ws) == {"type": "partial", "text": "what is"}
    assert await _frame(ws) == {"type": "final", "text": "what is left?"}
    assert await _frame(ws) == {"type": "endpoint", "complete": True}
    provider.readings["You have 2 tests left."] = "You have two tests left."
    await _say(ws, "a", "You have 2 tests left.")
    spoken = {"type": "speech", "id": "a", "audio": B64, "words": "You have two tests left."}
    assert await _frame(ws) == spoken
    assert await _said(ws, "a") == ([], "done")
    await ws.send_json({"type": "stop"})
    assert await _closed(ws)
    assert session.audio == [PCM] and session.closed == 1
    assert gateway.audits == [(panel.OP_VOICE, "started"), (panel.OP_VOICE, "ok")]


@pytest.mark.asyncio
async def test_core_ends_the_utterance_when_the_provider_does_not(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    provider.ends_utterances = False
    monkeypatch.setattr(duplex_voice._VadEndpointer, "_wait", lambda _self, _d: asyncio.sleep(0))
    ws = await gateway.open()
    provider.sessions[0].push(UtteranceEnd())
    provider.sessions[0].push(Transcript("stop it", True))
    assert (await _frame(ws))["type"] == "final"
    assert await _frame(ws) == {"type": "endpoint", "complete": True}
    await ws.close()


@pytest.mark.asyncio
async def test_secrets_are_redacted_both_ways(gateway: _Gw, provider: _Acme) -> None:
    ws = await gateway.open()
    provider.sessions[0].push(Transcript(f"key {SAMPLE_SLACK_BOT_TOKEN}", True))
    assert SAMPLE_SLACK_BOT_TOKEN not in (await _frame(ws))["text"]
    await ws.send_json({"type": "say", "id": "a", "text": f"It is {SAMPLE_SLACK_BOT_TOKEN}."})
    await _said(ws, "a")
    assert SAMPLE_SLACK_BOT_TOKEN not in provider.sessions[0].said[0][1]
    await ws.close()


@pytest.mark.asyncio
async def test_the_editions_own_patterns_are_redacted_too(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    """After the markup is out as well: taking it out can join what the pattern looks for."""
    monkeypatch.setattr(
        duplex_voice, "redact_via_context", lambda text: text.replace("ACME-1", "[masked]")
    )
    ws = await gateway.open()
    provider.sessions[0].push(Transcript("use ACME-1", True))
    assert (await _frame(ws))["text"] == "use [masked]"
    await _say(ws, "a", "Use ACME**-1** now.")
    # The page gives text-to-speech this form too.
    assert await _frame(ws, sentences=True) == {
        "type": "sentence",
        "id": "a",
        "text": "Use [masked] now.",
    }
    assert await _said(ws, "a") == ([B64], "done")
    assert provider.sessions[0].said == [("a", "Use [masked] now.")]
    await ws.close()


@pytest.mark.parametrize("last", [[Transcript("the last words", True), None], [], [Ended("x")]])
@pytest.mark.asyncio
async def test_a_stop_waits_for_the_last_words_and_not_for_ever(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch, last: list[Any]
) -> None:
    if not last:
        monkeypatch.setattr(duplex_voice, "DRAIN_SECS", 0)
    provider.last_words = last
    ws = await gateway.open()
    await ws.send_json({"type": "stop"})
    if len(last) > 1:
        assert await _frame(ws) == {"type": "final", "text": "the last words"}
    assert await _closed(ws)
    assert gateway.audits[-1] == (panel.OP_VOICE, "ok")


@pytest.mark.asyncio
async def test_the_page_hears_of_the_end_before_the_provider_is_closed(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    monkeypatch.setattr(duplex_voice, "CALL_SECS", FALLBACK_TIMEOUT_SECS)
    provider.may_close.clear()
    ws = await gateway.open()
    provider.sessions[0].push(Ended("gone"))
    assert (await _frame(ws))["code"] == duplex_voice.CODE_FAILED
    provider.may_close.set()
    assert await _closed(ws)


@pytest.mark.asyncio
async def test_markup_is_not_read(gateway: _Gw, provider: _Acme) -> None:
    ws = await gateway.open()
    await _say(ws, "a", "It is **done**.")
    assert await _said(ws, "a") == ([B64], "done")
    await _say(ws, "b", "[OPTIONS: Yes | No]")
    assert await _said(ws, "b") == ([], "done")
    assert provider.sessions[0].said == [("a", "It is done.")]
    await ws.close()


# ── the two rules, and the fall back ──


@pytest.mark.asyncio
async def test_speech_nobody_asked_for_is_dropped_and_the_words_still_come(
    gateway: _Gw, provider: _Acme
) -> None:
    ws = await gateway.open()
    (session,) = provider.sessions
    session.speak("", "I do not have that information.")
    session.speak("other", "Sure!")
    session.push(SpeechEnd("other"))
    session.push(Transcript("what time is it", True))
    assert await _frame(ws) == {"type": "final", "text": "what time is it"}
    await ws.close()


@pytest.mark.asyncio
async def test_other_words_are_not_played_and_the_next_sentence_goes_on(
    gateway: _Gw, provider: _Acme
) -> None:
    ws = await gateway.open()
    provider.readings["I did not send it."] = "I did send it."
    await _say(ws, "a", "I did not send it.")
    await _say(ws, "b", "The draft is open.")
    assert await _said(ws, "a") == ([], "fallback")
    assert await _said(ws, "b") == ([B64], "done")
    assert provider.sessions[0].interrupts == 1
    await ws.close()


@pytest.mark.asyncio
async def test_a_silent_sentence_falls_back_and_its_late_audio_is_dropped(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    monkeypatch.setattr(duplex_voice, "FIRST_AUDIO_SECS", 0)
    ws = await gateway.open()
    provider.readings["构建已经通过。"] = None
    await _say(ws, "a", "构建已经通过。")
    assert await _said(ws, "a") == ([], "fallback")
    provider.sessions[0].speak("a", "构建已经通过。")
    monkeypatch.setattr(duplex_voice, "FIRST_AUDIO_SECS", FALLBACK_TIMEOUT_SECS)
    await _say(ws, "b", "Done.")
    assert await _said(ws, "b") == ([B64], "done")
    await ws.close()


@pytest.mark.asyncio
async def test_a_sentence_ended_with_no_audio_falls_back(gateway: _Gw, provider: _Acme) -> None:
    ws = await gateway.open()
    await _asked(ws, provider.sessions[0], "Done.")
    provider.sessions[0].push(SpeechEnd("a"))
    assert await _said(ws, "a") == ([], "fallback")
    await ws.close()


@pytest.mark.parametrize("more", ["Anything else?", ""])
@pytest.mark.asyncio
async def test_more_than_the_sentence_is_cut(gateway: _Gw, provider: _Acme, more: str) -> None:
    ws = await gateway.open()
    (session,) = provider.sessions
    await _asked(ws, session, "Done.")
    session.speak("a", "Done.")
    session.speak("a", more, PCM * 1300)  # 13 seconds
    # Not "done": a question in it was not heard to its end.
    assert await _said(ws, "a") == ([B64], "interrupted")
    session.provider.readings["Ready."] = None
    await _say(ws, "b", "Ready.")
    session.speak("b", "Ready.", PCM * 1400)  # too long at once: nothing of it was heard
    assert await _said(ws, "b") == ([], "fallback")
    assert session.interrupts == 2
    await ws.close()


@pytest.mark.asyncio
async def test_a_piece_that_comes_right_at_the_deadline_is_too_late() -> None:
    """The deadline claims the sentence at once, before the step that says so has run."""
    sent: list[dict[str, Any]] = []

    async def send(frame: dict[str, Any]) -> None:
        sent.append(frame)

    session = _Session(_Acme())
    session.provider.readings["Done."] = None
    speaker = duplex_voice.Speaker(session, send)
    await speaker.say("a", "Done.")
    speaker._time_up()
    await speaker.on_speech(Speech("a", "Done.", PCM, 24000))
    await speaker.on_end(SpeechEnd("a"))
    await asyncio.gather(*speaker._tasks)
    assert [f.get("reason", f["type"]) for f in sent] == ["sentence", "fallback"]
    await speaker.aclose()


# ── a barge-in ──


@pytest.mark.asyncio
async def test_an_interrupt_stops_every_sentence_asked_for_so_far(
    gateway: _Gw, provider: _Acme
) -> None:
    ws = await gateway.open()
    (session,) = provider.sessions
    provider.readings.update({"One.": None, "Two.": None})
    await _say(ws, "a", "One.")
    await _say(ws, "b", "Two.")
    await ws.send_json({"type": "interrupt"})
    await _say(ws, "c", "Three.")
    assert await _said(ws, "c") == ([B64], "done")
    session.speak("a", "One.")
    session.push(Transcript("wait", False))
    assert await _frame(ws) == {"type": "partial", "text": "wait"}
    assert [say_id for say_id, _ in session.said] == ["a", "c"]
    assert session.interrupts == 1
    await ws.close()


@pytest.mark.asyncio
async def test_the_providers_own_stop_ends_that_sentence_alone(
    gateway: _Gw, provider: _Acme
) -> None:
    ws = await gateway.open()
    (session,) = provider.sessions
    await _asked(ws, session, "One.", "Two.")
    session.speak("a", "One.")
    session.push(SpeechEnd("a", "interrupted"))
    assert await _said(ws, "a") == ([B64], "interrupted")
    assert await _said(ws, "b") == ([B64], "done")
    assert session.interrupts == 0
    await ws.close()


# ── an error ──


async def _provider_ends(ws: Any, session: _Session) -> None:
    session.push(Ended("gone", "they said hello"))


async def _audio_refused(ws: Any, session: _Session) -> None:
    session.provider.takes_audio = False
    await ws.send_bytes(PCM)


async def _bad_audio(ws: Any, session: _Session) -> None:
    await _asked(ws, session, "Done.")
    session.speak("a", "Done.", b"\x00")


async def _stalled(ws: Any, session: _Session) -> None:
    await _asked(ws, session, "Done.")
    session.speak("a", "Done.")
    assert (await _frame(ws))["type"] == "speech"


@pytest.mark.parametrize("fail", [None, _provider_ends, _audio_refused, _bad_audio, _stalled])
@pytest.mark.asyncio
async def test_a_failure_ends_the_session_with_one_code_and_logs_no_words(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch, caplog: pytest.LogCaptureFixture, fail: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(duplex_voice, "STALL_SECS", 0)
    if fail is None:
        provider.problem = "they said hello"
        ws = await gateway.client.ws_connect(VOICE)
    else:
        ws = await gateway.open()
        await fail(ws, provider.sessions[0])
    frame = await _frame(ws)
    assert frame == {
        "type": "error",
        "code": duplex_voice.CODE_FAILED,
        "message": duplex_voice.CODE_FAILED,
    }
    assert await _closed(ws)
    assert provider.sessions[0].closed == 1
    assert gateway.audits[-1] == (panel.OP_VOICE, "error")
    assert "hello" not in caplog.text and "Done." not in caplog.text


@pytest.mark.asyncio
async def test_the_session_has_a_longest_time(
    gateway: _Gw, provider: _Acme, monkeypatch: Patch
) -> None:
    monkeypatch.setattr(duplex_voice, "MAX_SESSION_SECS", 0)
    ws = await gateway.client.ws_connect(VOICE)
    assert (await _frame(ws))["max_duration_ms"] == 0
    assert (await _frame(ws))["code"] == duplex_voice.CODE_CAP
    await ws.close()
    assert gateway.audits[-1] == (panel.OP_VOICE, "timeout")


@pytest.mark.parametrize(
    "frame",
    [
        "{",
        "[]",
        json.dumps({"type": "other"}),
        json.dumps({"type": "say", "id": "", "text": "x"}),
        json.dumps({"type": "say", "id": "a", "text": ""}),
        json.dumps({"type": "say", "id": "a", "text": "x" * 2001}),
        "x" * (duplex_voice.MAX_TEXT_FRAME_BYTES + 1),
        b"\x00",
    ],
)
@pytest.mark.asyncio
async def test_a_malformed_frame_ends_the_session(
    gateway: _Gw, provider: _Acme, frame: Any
) -> None:
    ws = await gateway.open()
    await (ws.send_bytes(frame) if isinstance(frame, bytes) else ws.send_str(frame))
    assert await _closed(ws)
    assert provider.sessions[0].said == [] and provider.sessions[0].closed == 1
