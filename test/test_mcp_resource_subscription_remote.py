"""Resource subscriptions on a remote Streamable HTTP MCP server (RFC §4.11, Phase 5).

``rfc-mcp-resource-subscriptions.md`` §4.11. The service subscribes on a loopback
:class:`FakeStreamableHttpServer` through a :class:`RemoteResourceHolder`; no
gateway daemon runs (``socket_path`` answers ``None``). The session's url entry,
its stored sign-in and the connector are injected, as the broker injects the
agent-spec lookup, the vault reader and the vetted connector.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

import aiohttp
import pytest
import pytest_asyncio
from fake_streamable_http_mcp_server import FakeStreamableHttpServer

from kiro_crew.config.integration_sections import McpResourceSubscriptionsConfig
from kiro_crew.mcp_gateway import resource_holder_http as rh
from kiro_crew.mcp_gateway.resource_holder_http import RemoteEntry, RemoteToken, classify_entry
from kiro_crew.mcp_gateway.resource_subscription_store import (
    HolderRecord,
    ResourceSubscriptionStore,
)
from kiro_crew.mcp_gateway.resource_subscriptions import (
    EVENT_MAY_HAVE_CHANGED,
    EVENT_PAUSED,
    EVENT_UPDATED,
    REFUSED_NOT_SIGNED_IN,
    REFUSED_NOT_SUBSCRIBABLE,
    REFUSED_REMOTE_DISABLED,
    REFUSED_TRANSPORT_UNSUPPORTED,
    RecordingSink,
    ResourceSubscriptionService,
    SubscribeRefused,
    pin_id,
)
from kiro_crew.testing.wait import async_wait_until

SESSION = "dashboard:remote-a"
OTHER = "dashboard:remote-b"
SERVER = "files"
URI = "kirofiles://artifact/art_1/comments"
URI2 = "kirofiles://artifact/art_2/comments"


class _Vault:
    """The stored sign-in, as the engine last wrote it."""

    def __init__(self, token: str = "tok-1") -> None:
        self.token: Optional[str] = token
        self.revision = 1
        self.expires_at_ms = 0

    def rotate(self, token: str) -> None:
        self.token = token
        self.revision += 1

    def reader(self, _url: str) -> Any:
        async def read() -> Optional[RemoteToken]:
            if self.token is None:
                return None
            return RemoteToken(self.token, self.expires_at_ms, f"rev-{self.revision}")

        return read


async def _plain_connector(_url: str) -> Any:
    return aiohttp.TCPConnector


@pytest_asyncio.fixture
async def server():
    fake = await FakeStreamableHttpServer().start()
    yield fake
    await fake.stop()


@pytest.fixture(autouse=True)
def _no_leftover_links():
    yield
    assert not rh._LINKS, "a remote link outlived its holders"


def _service(
    tmp_path: Path,
    sink: RecordingSink,
    vault: _Vault,
    entry: Optional[dict[str, Any]],
    *,
    remote_enabled: bool = True,
    ping: float = 0.2,
    still_admitted: bool = True,
) -> ResourceSubscriptionService:
    settings = McpResourceSubscriptionsConfig(enabled=True, remote_enabled=remote_enabled)

    async def remote_entry(_session_key: str, name: str) -> Optional[RemoteEntry]:
        return classify_entry(entry) if name == SERVER else None

    remote_still_admitted = _admits(still_admitted)

    return ResourceSubscriptionService(
        store=ResourceSubscriptionStore(tmp_path / "store" / "subscriptions.json"),
        socket_path=lambda: None,
        sink=sink,
        settings=lambda: settings,
        ping_interval_secs=ping,
        reconnect_delay_secs=0.05,
        remote_entry=remote_entry,
        remote_tokens=vault.reader,
        remote_connector=_plain_connector,
        remote_still_admitted=remote_still_admitted,
    )


def _admits(answer: bool) -> Any:
    async def check(_record: HolderRecord) -> bool:
        return answer

    return check


async def _subscribed(
    service: ResourceSubscriptionService, session: str = SESSION, uri: str = URI
) -> dict:
    return await service.subscribe(session, SERVER, uri, instruction="read the new comment")


@pytest.mark.asyncio
async def test_update_on_the_listen_stream_reaches_the_sink_once(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service)
        assert server.subscriptions == [("resources/subscribe", URI)]
        await async_wait_until(lambda: server.stream_count() == 1)
        # An update for a URI nobody holds is dropped.
        server.send(
            {"jsonrpc": "2.0", "method": "notifications/resources/updated", "params": {"uri": URI2}}
        )
        assert server.push(URI) == 1
        await async_wait_until(lambda: sink.of(EVENT_UPDATED, URI))
        assert len(sink.of(EVENT_UPDATED)) == 1
        assert not sink.of(EVENT_UPDATED, URI2)
        assert pin_id(service.records(SESSION)[0]).startswith("remote:")
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_session_the_server_ended_is_started_again_with_one_gap(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url}, ping=0.1)
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: server.stream_count() == 1)
        first = server.live_sessions[0]
        server.end_session(first)
        await async_wait_until(lambda: sink.of(EVENT_MAY_HAVE_CHANGED, URI))
        await async_wait_until(lambda: server.stream_count() == 1)
        assert server.live_sessions and server.live_sessions[0] != first
        assert server.subscriptions == [("resources/subscribe", URI)] * 2
        assert len(sink.of(EVENT_MAY_HAVE_CHANGED, URI)) == 1
        server.push(URI)
        await async_wait_until(lambda: sink.of(EVENT_UPDATED, URI))
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_two_sessions_share_one_upstream_session_and_subscribe(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service, SESSION)
        await _subscribed(service, OTHER)
        assert server.calls.count("initialize") == 1
        assert server.subscriptions == [("resources/subscribe", URI)]
        await async_wait_until(lambda: server.stream_count() == 1)
        server.push(URI)
        await async_wait_until(lambda: len(sink.of(EVENT_UPDATED, URI)) == 2)
        assert {e.session_key for e in sink.of(EVENT_UPDATED, URI)} == {SESSION, OTHER}

        assert await service.unsubscribe(SESSION, SERVER, URI)
        assert ("resources/unsubscribe", URI) not in server.subscriptions
        server.push(URI)
        await async_wait_until(lambda: len(sink.of(EVENT_UPDATED, URI)) == 3)
        assert sink.of(EVENT_UPDATED, URI)[-1].session_key == OTHER

        assert await service.unsubscribe(OTHER, SERVER, URI)
        assert server.subscriptions[-1] == ("resources/unsubscribe", URI)
        await async_wait_until(lambda: "DELETE" in server.calls)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_throttled_reconnect_waits_and_never_pauses(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url}, ping=0.1)
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: server.stream_count() == 1)
        server.throttle = (429, "1")
        server.end_session()
        await async_wait_until(
            lambda: server.calls.count("initialize") == 1 and len(server.auths) > 3
        )
        assert not sink.of(EVENT_PAUSED)
        server.throttle = None
        await async_wait_until(lambda: server.calls.count("initialize") == 2)
        await async_wait_until(lambda: sink.of(EVENT_MAY_HAVE_CHANGED, URI))
        assert not sink.of(EVENT_PAUSED)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_server_with_no_listen_stream_is_refused_not_subscribable(tmp_path, server):
    server.get_status = 405
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        with pytest.raises(SubscribeRefused) as refused:
            await _subscribed(service)
        assert refused.value.code == REFUSED_NOT_SUBSCRIBABLE
        assert not service.records(SESSION)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed(tmp_path, server):
    server.redirect_to = server.url.replace("/mcp", "/elsewhere")
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        with pytest.raises(SubscribeRefused):
            await _subscribed(service)
        assert server.redirect_hits == 0
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_the_bearer_is_presented_fresh_and_leaks_nowhere(tmp_path, server, caplog):
    caplog.set_level(logging.DEBUG)
    sink, vault = RecordingSink(), _Vault("tok-1")
    service = _service(tmp_path, sink, vault, {"url": server.url}, ping=0.1)
    await service.start()
    try:
        await _subscribed(service)
        # The engine refreshed: the next ping carries the new token, and the
        # server (which adopts the latest bearer) keeps the session.
        vault.rotate("tok-2")
        server.bearer = "tok-2"
        seen = len(server.auths)
        await async_wait_until(lambda: "Bearer tok-2" in server.auths[seen:])
        assert server.calls.count("initialize") == 1
        server.push(URI)
        await async_wait_until(lambda: sink.of(EVENT_UPDATED, URI))
        store_text = (tmp_path / "store" / "subscriptions.json").read_text()
        record = json.loads(store_text)["holders"][0]
        assert record["transport"] == "http" and "register" not in record
        for secret in ("tok-1", "tok-2"):
            assert secret not in store_text
            assert secret not in caplog.text
            assert all(secret not in repr(e) for e in sink.events)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_sign_in_the_server_rejects_pauses_sign_in_required(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url}, ping=0.1)
    await service.start()
    try:
        await _subscribed(service)
        server.bearer = "revoked-elsewhere"
        server.end_session()
        await async_wait_until(lambda: sink.of(EVENT_PAUSED, URI))
        assert "did not accept the stored sign-in" in sink.of(EVENT_PAUSED, URI)[0].reason
        assert "tok-1" not in sink.of(EVENT_PAUSED, URI)[0].reason
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry, vault_token, remote_enabled, code",
    [
        ({"url": "URL"}, "tok-1", False, REFUSED_REMOTE_DISABLED),
        ({"url": "URL", "type": "sse"}, "tok-1", True, REFUSED_TRANSPORT_UNSUPPORTED),
        ({"url": "URL", "headers": {"X-Key": "v"}}, "tok-1", True, REFUSED_TRANSPORT_UNSUPPORTED),
        ({"url": "http://example.com/mcp"}, "tok-1", True, REFUSED_TRANSPORT_UNSUPPORTED),
        ({"url": "URL"}, None, True, REFUSED_NOT_SIGNED_IN),
    ],
)
async def test_refusals_for_a_url_entry(tmp_path, server, entry, vault_token, remote_enabled, code):
    entry = {k: (server.url if v == "URL" else v) for k, v in entry.items()}
    sink, vault = RecordingSink(), _Vault()
    vault.token = vault_token
    service = _service(tmp_path, sink, vault, entry, remote_enabled=remote_enabled)
    await service.start()
    try:
        with pytest.raises(SubscribeRefused) as refused:
            await _subscribed(service)
        assert refused.value.code == code
        assert server.calls == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_restart_restores_the_remote_holder_with_one_gap(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    await _subscribed(service)
    await service.close()
    await async_wait_until(lambda: server.stream_count() == 0)

    sink2 = RecordingSink()
    service2 = _service(tmp_path, sink2, vault, {"url": server.url})
    await service2.start()
    try:
        await async_wait_until(lambda: sink2.of(EVENT_MAY_HAVE_CHANGED, URI))
        await async_wait_until(lambda: server.stream_count() == 1)
        server.push(URI)
        await async_wait_until(lambda: sink2.of(EVENT_UPDATED, URI))
    finally:
        await service2.close()


@pytest.mark.asyncio
async def test_server_requests_are_declined_and_oversize_events_skipped(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: server.stream_count() == 1)
        server.send({"jsonrpc": "2.0", "id": "srv-1", "method": "elicitation/create", "params": {}})
        server.send({"jsonrpc": "2.0", "id": "srv-2", "method": "ping"})
        await async_wait_until(lambda: len(server.client_answers) == 2)
        by_id = {a["id"]: a for a in server.client_answers}
        assert by_id["srv-1"]["error"]["code"] == -32601
        assert by_id["srv-2"]["result"] == {}
        big = {
            "jsonrpc": "2.0",
            "method": "notifications/resources/updated",
            "params": {"uri": URI, "pad": "x" * (rh.MAX_EVENT_BYTES + 1)},
        }
        server.send(big)
        server.push(URI)
        await async_wait_until(lambda: sink.of(EVENT_UPDATED, URI))
        assert len(sink.of(EVENT_UPDATED, URI)) == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_stored_remote_subscription_stays_down_while_the_switch_is_off(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    await _subscribed(service)
    await service.close()
    await async_wait_until(lambda: server.stream_count() == 0)
    calls, auths = len(server.calls), len(server.auths)

    service2 = _service(tmp_path, RecordingSink(), vault, {"url": server.url}, remote_enabled=False)
    await service2.start()
    try:
        assert service2.records(SESSION) and service2.holder(SESSION, SERVER) is None
        assert (len(server.calls), len(server.auths)) == (calls, auths)
    finally:
        await service2.close()


@pytest.mark.asyncio
async def test_a_stored_remote_subscription_its_session_no_longer_admits_stays_down(
    tmp_path, server
):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    await _subscribed(service)
    await service.close()
    await async_wait_until(lambda: server.stream_count() == 0)
    calls = len(server.calls)

    service2 = _service(tmp_path, RecordingSink(), vault, {"url": server.url}, still_admitted=False)
    await service2.start()
    try:
        assert service2.records(SESSION) and service2.holder(SESSION, SERVER) is None
        assert service2.pinned_backends() == set()
        assert len(server.calls) == calls
    finally:
        await service2.close()


@pytest.mark.asyncio
async def test_a_live_holder_refuses_a_uri_once_its_session_drops_the_server(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    entry: dict[str, Any] = {"url": server.url}
    service = _service(tmp_path, sink, vault, entry)
    await service.start()
    try:
        await _subscribed(service)
        entry["headers"] = {"X-Key": "v"}  # the session's entry changed shape
        with pytest.raises(SubscribeRefused) as refused:
            await _subscribed(service, uri=URI2)
        assert refused.value.code == "server_not_attached"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_listen_stream_that_always_answers_404_backs_off(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: server.stream_count() == 1)
        server.get_status = 404
        server.end_session()
        before = len(server.initialize_times)
        await async_wait_until(lambda: len(server.initialize_times) >= before + 4)
        times = server.initialize_times[before:]
        gaps = [later - earlier for earlier, later in zip(times, times[1:])]
        # Each retry waits at least the doubled backoff (0.05 s, 0.1 s, 0.2 s):
        # a lower bound a sleep always meets, never a tight loop.
        assert all(gap >= 0.05 * 2**i * 0.9 for i, gap in enumerate(gaps)), gaps
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_an_address_lookup_failing_on_reconnect_retries_instead_of_pausing(tmp_path, server):
    from kiro_crew.link_unfurl import UnfurlRejected

    sink, vault = RecordingSink(), _Vault()
    failing = {"on": False, "refused": 0}

    async def connector(_url: str) -> Any:
        if failing["on"]:
            failing["refused"] += 1
            raise UnfurlRejected("blocked_url")
        return aiohttp.TCPConnector

    service = _service(tmp_path, sink, vault, {"url": server.url})
    service._remote_connector = connector
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: server.stream_count() == 1)
        failing["on"] = True
        server.end_session()
        # Two refused lookups in a row: the link retried after the first.
        await async_wait_until(lambda: failing["refused"] >= 2)
        assert not sink.of(EVENT_PAUSED)
        failing["on"] = False
        await async_wait_until(lambda: sink.of(EVENT_MAY_HAVE_CHANGED, URI))
        assert not sink.of(EVENT_PAUSED)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_turning_the_switch_off_refuses_a_new_uri_on_a_live_holder(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    settings = McpResourceSubscriptionsConfig(enabled=True, remote_enabled=True)
    service = _service(tmp_path, sink, vault, {"url": server.url})
    service._settings = lambda: settings
    await service.start()
    try:
        await _subscribed(service)
        settings.remote_enabled = False
        with pytest.raises(SubscribeRefused) as refused:
            await _subscribed(service, uri=URI2)
        assert refused.value.code == REFUSED_REMOTE_DISABLED
        assert ("resources/subscribe", URI2) not in server.subscriptions
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_a_redirect_on_a_live_link_is_a_refusal_not_a_crash(tmp_path, server):
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service)
        server.redirect_to = server.url.replace("/mcp", "/elsewhere")
        with pytest.raises(SubscribeRefused):
            await _subscribed(service, uri=URI2)
        assert URI2 not in service.records(SESSION)[0].uris
        assert server.redirect_hits == 0
    finally:
        await service.close()


def test_two_stored_sign_ins_for_one_url_present_neither(monkeypatch):
    from kiro_crew import mcp_grant_kas

    monkeypatch.setattr(mcp_grant_kas, "persistence_enabled", lambda: True)
    monkeypatch.setattr(
        mcp_grant_kas,
        "kas_grant_revisions",
        lambda _url, **_kw: {"kiro.mcp.x.tokens": "r1", "kiro.mcp.x.kiro-path-tokens": "r2"},
    )
    read: list[str] = []
    from kiro_crew.agent_sdk import remote_mcp_grant

    monkeypatch.setattr(remote_mcp_grant, "grant_entry", lambda name: read.append(name))
    assert rh._read_vault_token("https://files.example/mcp") is None
    assert read == []


@pytest.mark.parametrize("backend, refused", [("kas", False), ("claude", True)])
def test_only_a_kas_session_presents_the_vault_sign_in(monkeypatch, backend, refused):
    from types import SimpleNamespace

    seen: list[tuple[str, str, str]] = []

    def fake_stored_entry(agent, server, work_dir, session_key=""):
        seen.append((agent, server, work_dir))
        return RemoteEntry(url="https://files.example/mcp", agent=agent, work_dir=work_dir)

    monkeypatch.setattr(rh, "stored_entry", fake_stored_entry)
    inner = SimpleNamespace(
        _session_agent="worker", cwd="/session/checkout", _work_dir="/runtime", backend=backend
    )
    entry = rh.entry_for_provider(SimpleNamespace(client=inner), SERVER, SESSION)
    assert entry is not None and bool(entry.unsupported) is refused
    # The session's own checkout, not the shared runtime's.
    assert seen == [("worker", SERVER, "/session/checkout")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        [b'data: {"a": 1}\r\r'],
        [b'data: {"a": 1}\r\n\r\n'],
        [b'data: {"a": 1}\r', b"\n\r", b"\n"],
        [b'data: {"a": 1}\n\n'],
    ],
)
async def test_every_sse_line_ending_yields_the_event(chunks):
    class _Content:
        async def iter_any(self):
            for chunk in chunks:
                yield chunk

    got = [msg async for msg in rh._sse_messages(_Content())]
    assert got == [{"a": 1}]


@pytest.mark.asyncio
async def test_a_lone_cr_ends_an_event_without_waiting_for_more_bytes():
    import asyncio

    idle = asyncio.Event()

    class _Content:
        async def iter_any(self):
            yield b'data: {"a": 1}\r\r'
            await idle.wait()  # the stream then goes quiet

    stream = rh._sse_messages(_Content())
    assert await asyncio.wait_for(stream.__anext__(), 5) == {"a": 1}
    idle.set()
    await stream.aclose()


@pytest.mark.asyncio
async def test_an_update_ahead_of_the_subscribe_answer_is_reported(tmp_path, server):
    server.update_before_subscribe_answer = True
    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    try:
        await _subscribed(service)
        await async_wait_until(lambda: sink.of(EVENT_UPDATED, URI))
        assert len(sink.of(EVENT_UPDATED, URI)) == 1
    finally:
        await service.close()


def test_a_sign_in_held_apart_by_an_engine_is_not_presented(monkeypatch):
    from kiro_crew import mcp_grant_kas
    from kiro_crew.agent_sdk import remote_mcp_grant

    monkeypatch.setattr(mcp_grant_kas, "persistence_enabled", lambda: True)
    monkeypatch.setattr(remote_mcp_grant, "sign_in_held_apart", lambda _names: True)
    read: list[str] = []
    monkeypatch.setattr(remote_mcp_grant, "grant_entry", lambda name: read.append(name))
    assert rh._read_vault_token("https://files.example/mcp") is None
    assert read == []


@pytest.mark.asyncio
async def test_a_dormant_remote_subscription_is_listed_paused(tmp_path, server):
    from kiro_crew.dashboard.handlers.resource_subscriptions import rows_for

    sink, vault = RecordingSink(), _Vault()
    service = _service(tmp_path, sink, vault, {"url": server.url})
    await service.start()
    await _subscribed(service)
    await service.close()

    service2 = _service(tmp_path, RecordingSink(), vault, {"url": server.url}, still_admitted=False)
    await service2.start()
    try:
        rows = rows_for(service2.records(SESSION))
        assert [r["state"] for r in rows] == ["paused"]
        assert "subscribe again" in rows[0]["reason"]
    finally:
        await service2.close()


@pytest.mark.asyncio
async def test_a_server_moved_to_another_url_starts_with_only_the_new_uri(tmp_path, server):
    other = await FakeStreamableHttpServer().start()
    try:
        sink, vault = RecordingSink(), _Vault()
        service = _service(tmp_path, sink, vault, {"url": server.url})
        await service.start()
        await _subscribed(service)
        await service.close()

        service2 = _service(
            tmp_path, RecordingSink(), vault, {"url": other.url}, still_admitted=False
        )
        await service2.start()
        try:
            await _subscribed(service2, uri=URI2)
            assert other.subscriptions == [("resources/subscribe", URI2)]
            assert service2.records(SESSION)[0].uris == [URI2]
        finally:
            await service2.close()
    finally:
        await other.stop()


def test_the_link_key_keeps_path_case_and_folds_the_host():
    assert rh.link_key("https://Files.Example/MCP", "s") == rh.link_key(
        "https://files.example/MCP", "s"
    )
    assert rh.link_key("https://files.example/MCP", "s") != rh.link_key(
        "https://files.example/mcp", "s"
    )


def test_a_remote_record_round_trips_and_an_older_reader_skips_it():
    record = HolderRecord(
        session_key=SESSION,
        channel_id="",
        server=SERVER,
        register={},
        initialize={},
        uris=[URI],
        transport="http",
        url="https://files.example/mcp",
    )
    raw = record.to_json()
    assert "register" not in raw and "initialize" not in raw
    again = HolderRecord.from_json(raw)
    assert again is not None and again.remote and again.url == record.url
    # What a build without §4.11 checks: dict register and initialize.
    assert not isinstance(raw.get("register"), dict)
