"""Resource subscriptions on a remote Streamable HTTP MCP server.

``rfc-mcp-resource-subscriptions.md`` §4.11. The stdio holder
(:mod:`kiro_crew.mcp_gateway.resource_holder`) is a stub on the gateway daemon,
and a ``url`` entry has no daemon backend, so this module speaks MCP Streamable
HTTP itself (:data:`PROTOCOL_VERSION`), from the Kiro Crew server process.

- :class:`RemoteResourceHolder` is one session's holder on one server, with the
  surface the service drives a stdio holder through and the same
  :class:`~kiro_crew.mcp_gateway.resource_holder.HolderListener`.
- Underneath, every holder on one (url, sign-in) borrows ONE :class:`_RemoteLink`,
  so one upstream MCP session and one listen stream serve every Crew session
  that subscribes there (a hosted server may cap sessions per person, §4.11.3).
  A URI is subscribed upstream once and unsubscribed when its last holder lets go.
- The bearer is the one the session's engine keeps for the url in the grant
  vault, read before each connect and each ping. The holder never refreshes it
  (§4.11.5): a server that rotates refresh tokens and revokes a reused one would
  sign the engine out.

What reaches the listener is a tracked URI only; nothing else a server sends is
acted on. No token or header value is logged, stored or put in a reason.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from kiro_crew.mcp_gateway.backend_wire import _log_safe_identifier
from kiro_crew.mcp_gateway.resource_holder import (
    CAPACITY_RETRY_MAX_SECS,
    PAUSED_NOT_SUBSCRIBABLE,
    PING_INTERVAL_SECS,
    RECONNECT_DELAY_MAX_SECS,
    RECONNECT_DELAY_SECS,
    REQUEST_TIMEOUT_SECS,
    HolderListener,
    HolderNotLive,
    HolderPaused,
    bound_reason,
)

logger = logging.getLogger(__name__)

#: The protocol version the holder's own ``initialize`` asks for (§4.11.4).
PROTOCOL_VERSION = "2025-03-26"
#: Versions a server may answer with that speak Streamable HTTP with the
#: ``MCP-Protocol-Version`` header; any other answer pauses the holder.
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2025-03-26", "2025-06-18", "2025-11-25"})
#: ``clientInfo.name`` of the holder's ``initialize``.
CLIENT_NAME = "kirocrew-resource-holder"
#: :attr:`HolderPaused.code` when the stored sign-in is gone or expired (§4.11.4).
PAUSED_SIGN_IN_REQUIRED = "sign_in_required"
#: A stored access token this close to its ``expires_at`` is treated as expired.
TOKEN_EXPIRY_SKEW_SECS = 30.0
#: Largest single SSE event or JSON answer accepted; a bigger event is skipped. A
#: ``resources/updated`` notification is a few hundred bytes.
MAX_EVENT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class RemoteToken:
    """One stored sign-in, read from the vault. ``repr`` hides the token."""

    access_token: str
    #: Milliseconds since the epoch, 0 when the entry carries none.
    expires_at_ms: int
    #: The vault entry's revision, so a re-read can tell a newer sign-in apart.
    revision: str

    def __repr__(self) -> str:  # never print the bearer
        return f"RemoteToken(revision={self.revision!r}, expires_at_ms={self.expires_at_ms})"

    def expired(self, now: float) -> bool:
        return (
            bool(self.expires_at_ms) and self.expires_at_ms / 1000.0 <= now + TOKEN_EXPIRY_SKEW_SECS
        )


#: Reads the current sign-in for one url; ``None`` when none is stored.
TokenReader = Callable[[], Awaitable[Optional[RemoteToken]]]
#: Vets the url once and answers a maker of aiohttp connectors pinned to the
#: vetted address, one per client session of a connect (§4.11.4).
ConnectorFactory = Callable[[str], Awaitable[Callable[[], Any]]]


@dataclass(frozen=True)
class RemoteTarget:
    """What a remote holder needs: whose holder, which server, which url."""

    session_key: str
    server: str
    url: str


def link_key(url: str, sign_in: str) -> str:
    """The registry key of the link a holder on *url* with sign-in *sign_in* shares.

    Only the scheme and host are case-folded: a path or query differing in case
    names another endpoint, so it gets another link.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url.strip())
    normalized = urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, parts.fragment)
    )
    return hashlib.sha256(f"{normalized}\x00{sign_in}".encode("utf-8")).hexdigest()


class _SessionEnded(Exception):
    """The server answered 404 for the session id: start a new session."""


class _Throttled(Exception):
    """429/503 with a wait the server named."""

    def __init__(self, status: int, wait: float) -> None:
        super().__init__(f"the server answered {status}")
        self.wait = wait


class _Unauthorized(Exception):
    """401: the bearer was not accepted."""


def _retry_after(value: Optional[str]) -> float:
    try:
        wait = float(value or "")
    except ValueError:
        return 0.0
    if not math.isfinite(wait) or wait <= 0:
        return 0.0
    return min(wait, CAPACITY_RETRY_MAX_SECS)


def _sse_event(data: list[bytes]) -> Optional[dict[str, Any]]:
    try:
        msg = json.loads(b"\n".join(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return msg if isinstance(msg, dict) else None


async def _sse_messages(content: Any) -> Any:
    """Each JSON object an event stream carries; oversize and malformed events are skipped.

    Lines are split here rather than by aiohttp's line reader, whose own line
    limit would end the stream on a long event instead of skipping it. At most
    :data:`MAX_EVENT_BYTES` of one event is buffered.
    """
    pending = bytearray()
    data: list[bytes] = []
    size = 0
    oversize = False
    # Where the next scan starts: only new bytes are scanned, so a long line is
    # never rescanned from its start.
    scan = 0
    skip_lf = False
    async for chunk in content.iter_any():
        pending += chunk
        while True:
            # SSE ends a line with CRLF, LF or CR alone.
            ends = [i for i in (pending.find(b"\r", scan), pending.find(b"\n", scan)) if i >= 0]
            if not ends:
                scan = len(pending)
                if len(pending) > MAX_EVENT_BYTES:
                    # Inside one overlong line: keep nothing of it.
                    oversize, data = True, []
                    pending.clear()
                    scan = 0
                break
            cut = min(ends)
            step = 1
            if cut == 0 and skip_lf and pending[0] == 0x0A:
                # The LF of a CRLF whose CR ended the previous chunk.
                del pending[:1]
                skip_lf = False
                continue
            skip_lf = False
            if pending[cut] == 0x0D:
                if cut + 1 == len(pending):
                    # A CR last in the chunk ends its line now; a LF that
                    # follows in the next chunk is the rest of a CRLF.
                    skip_lf = True
                elif pending[cut + 1] == 0x0A:
                    step = 2
            line = bytes(pending[:cut])
            del pending[: cut + step]
            scan = 0
            if not line:
                if data and not oversize and (msg := _sse_event(data)) is not None:
                    yield msg
                data, size, oversize = [], 0, False
            elif line.startswith(b"data:") and not oversize:
                chunk_data = line[5:].lstrip(b" ")
                # The separator counts too, so empty fields cannot grow the list unbounded.
                size += len(chunk_data) + 1
                if size > MAX_EVENT_BYTES:
                    oversize, data = True, []
                else:
                    data.append(chunk_data)


class _RemoteLink:
    """One upstream MCP session on one url, shared by every holder on it."""

    def __init__(
        self,
        key: str,
        url: str,
        server: str,
        tokens: TokenReader,
        connector: ConnectorFactory,
        *,
        ping_interval_secs: float,
        reconnect_delay_secs: float,
        on_empty: Callable[["_RemoteLink"], None],
    ) -> None:
        self.key = key
        self.url = url
        self.server = server
        self._tokens = tokens
        self._connector = connector
        self._ping_interval = ping_interval_secs
        self._reconnect_delay = reconnect_delay_secs
        self._on_empty = on_empty
        #: URI -> the holders tracking it; subscribed upstream while non-empty.
        self._refs: dict[str, set[RemoteResourceHolder]] = {}
        self._holders: set[RemoteResourceHolder] = set()
        self._session_id = ""
        #: The version the server chose in ``initialize``; sent on every later request.
        self._protocol_version = ""
        #: Set by the listen stream once its status and content type are good.
        self._listening = asyncio.Event()
        #: The least wait before the next connect a server asked for (``Retry-After``).
        self._retry_floor = 0.0
        self._token: Optional[RemoteToken] = None
        self._posts: Any = None
        #: The current connect's maker of pinned connectors.
        self._make_connector: Optional[Callable[[], Any]] = None
        self._next_id = 0
        self._live = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._joins: set["asyncio.Future[None]"] = set()
        #: Held across each refcount change and its upstream call, so a subscribe
        #: and an unsubscribe of one URI never cross on the wire.
        self._ops = asyncio.Lock()
        #: Set to end the live session at once, so the run loop reconnects,
        #: re-subscribes every ref and reports a gap.
        self._kick = asyncio.Event()
        #: Whether the current connect reached live, for the backoff.
        self._went_live = False
        #: URIs the current upstream session has accepted a subscribe for.
        self._upstream: set[str] = set()
        #: Per URI, the holders whose subscribe is unanswered, and whether an
        #: update arrived for it meanwhile.
        self._pending: dict[str, dict[RemoteResourceHolder, bool]] = {}
        self._gap_pending = False
        self.paused_reason = ""
        self.paused_code = ""
        self.last_failure = ""

    # -- membership ----------------------------------------------------------

    def attach(self, holder: "RemoteResourceHolder") -> None:
        new = [uri for uri in holder._uris if not self._refs.get(uri)]
        self._holders.add(holder)
        for uri in holder._uris:
            self._refs.setdefault(uri, set()).add(holder)
        if self._task is None or self._task.done():
            if holder._resumed:
                self._gap_pending = True
            self.paused_reason = self.paused_code = ""
            self._task = asyncio.create_task(self._run(), name=f"mcp-remote-link-{self.server}")
        elif self._live.is_set():
            # Joining a live session: subscribe what nobody held yet, and tell a
            # restored holder what it may have missed. Not live: the next
            # connect subscribes every ref and reports the gap.
            join = asyncio.ensure_future(self._join(holder, new))
            self._joins.add(join)
            join.add_done_callback(self._joins.discard)
        elif holder._resumed:
            self._gap_pending = True

    async def detach(self, holder: "RemoteResourceHolder") -> None:
        self._holders.discard(holder)
        for uri in list(holder._uris):
            await self.release(holder, uri)
        if not self._holders:
            self._on_empty(self)
            await self.close()

    @property
    def is_live(self) -> bool:
        return self._live.is_set()

    async def wait_live(self, timeout: float) -> None:
        live = asyncio.ensure_future(self._live.wait())
        task = self._task
        waiters: set[Any] = {live}
        if task is not None:
            waiters.add(task)
        try:
            await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            live.cancel()

    # -- requests ------------------------------------------------------------

    def _headers(self, *, accept: str) -> dict[str, str]:
        headers = {"Accept": accept, "Content-Type": "application/json"}
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token.access_token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _check_status(self, status: int, headers: Any) -> None:
        if status == 404 and self._session_id:
            raise _SessionEnded()
        if status == 401:
            raise _Unauthorized()
        if status in (429, 503):
            raise _Throttled(status, _retry_after(headers.get("Retry-After")))
        if 300 <= status < 400:
            raise HolderPaused(
                bound_reason(
                    f"{self.server!r} answered a redirect (HTTP {status}); redirects are not followed"
                )
            )
        if status >= 400:
            raise ConnectionError(f"the server answered HTTP {status}")

    async def _post(self, frame: dict[str, Any]) -> Optional[dict[str, Any]]:
        """POST one message; the JSON-RPC answer for a request, ``None`` for a notification."""
        session = self._posts
        if session is None:
            raise ConnectionError("the link has no open session")
        async with session.post(
            self.url,
            data=json.dumps(frame),
            headers=self._headers(accept="application/json, text/event-stream"),
            allow_redirects=False,
            timeout=_timeout(REQUEST_TIMEOUT_SECS),
        ) as resp:
            self._check_status(resp.status, resp.headers)
            sid = resp.headers.get("Mcp-Session-Id")
            if sid and not self._session_id:
                self._session_id = sid
            if "id" not in frame or "method" not in frame:
                return None
            ctype = resp.headers.get("Content-Type", "")
            if ctype.startswith("text/event-stream"):
                async for msg in _sse_messages(resp.content):
                    if msg.get("id") == frame["id"] and "method" not in msg:
                        return msg
                    await self._dispatch(msg)
                raise ConnectionError(f"{frame['method']} stream ended without an answer")
            body = bytearray()
            async for chunk in resp.content.iter_any():
                body += chunk
                if len(body) > MAX_EVENT_BYTES:
                    raise ConnectionError(f"{frame['method']} answer is too large")
            try:
                msg = json.loads(bytes(body).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ConnectionError(f"{frame['method']} answer is not JSON") from exc
            if not isinstance(msg, dict):
                raise ConnectionError(f"{frame['method']} answer is not an object")
            return msg

    async def request(self, method: str, params: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        self._next_id += 1
        frame: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": f"kc-remote-{self._next_id}",
            "method": method,
        }
        if params is not None:
            frame["params"] = params
        reply = await self._post(frame)
        assert reply is not None
        return reply

    # -- subscriptions -------------------------------------------------------

    async def subscribe(self, holder: "RemoteResourceHolder", uri: str) -> dict[str, Any]:
        async with self._ops:
            if not self._live.is_set():
                raise HolderNotLive("the remote holder has no live session")
            if uri in self._upstream:
                # The current upstream session already confirmed this URI.
                self._refs.setdefault(uri, set()).add(holder)
                return {"jsonrpc": "2.0", "result": {}}
            # A server may send the first update before the subscribe's answer: it
            # is held for the pending holder and reported once the answer accepts.
            held = self._pending.setdefault(uri, {})
            held[holder] = False
            try:
                reply = await self.request("resources/subscribe", {"uri": uri})
            except BaseException as exc:
                # The server may have applied it: a new session starts from the
                # refs, no sooner than a wait the server named.
                if isinstance(exc, _Throttled):
                    self._retry_floor = max(self._retry_floor, exc.wait)
                self._kick.set()
                raise
            finally:
                updated = held.pop(holder, False)
                if not held:
                    self._pending.pop(uri, None)
            if "result" in reply:
                self._upstream.add(uri)
                self._refs.setdefault(uri, set()).add(holder)
                if updated:
                    holder._listener.on_update(uri)
            elif "error" not in reply:
                self._kick.set()
                raise ConnectionError("resource subscribe reply did not contain a result")
            return reply

    async def release(self, holder: "RemoteResourceHolder", uri: str) -> None:
        try:
            await self._ops.acquire()
        except asyncio.CancelledError:
            # Cancelled before the upstream call: drop the ref anyway, and start
            # over from the refs if that leaves the URI held upstream by no one.
            if self._drop_ref(holder, uri):
                self._kick.set()
            raise
        try:
            if not self._drop_ref(holder, uri) or not self._live.is_set():
                return
            try:
                reply = await self.request("resources/unsubscribe", {"uri": uri})
            except BaseException as exc:
                # Unconfirmed (a timeout, the caller's cancel): start over from the refs.
                self._kick.set()
                if not isinstance(exc, Exception):
                    raise
                logger.info("remote holder: unsubscribe was not answered: %s", type(exc).__name__)
                return
            if "result" not in reply:
                # The server may still hold it: start over from the refs alone.
                self._kick.set()
        finally:
            self._ops.release()

    def _drop_ref(self, holder: "RemoteResourceHolder", uri: str) -> bool:
        """Drop *holder*'s ref on *uri*; whether that was the URI's last one."""
        holders = self._refs.get(uri)
        if holders is None:
            return False
        holders.discard(holder)
        if holders:
            return False
        del self._refs[uri]
        self._upstream.discard(uri)
        return True

    async def _join(self, holder: "RemoteResourceHolder", uris: list[str]) -> None:
        try:
            async with self._ops:
                for uri in uris:
                    if not self._live.is_set():
                        return  # the next connect subscribes it and reports the gap
                    reply = await self.request("resources/subscribe", {"uri": uri})
                    if "error" in reply:
                        await self._refuse_uri(uri, reply)
                    elif "result" in reply:
                        self._upstream.add(uri)
                    else:
                        raise ConnectionError("resource subscribe reply did not contain a result")
            if holder._resumed and holder._uris:
                holder._listener.on_gap(list(holder._uris))
        except Exception as exc:  # noqa: BLE001 - reconnect: it re-subscribes and reports the gap
            logger.info("remote holder: a joining subscribe failed: %s", type(exc).__name__)
            if holder._resumed:
                self._gap_pending = True
            self._kick.set()

    # -- the session ---------------------------------------------------------

    async def _read_token(self) -> RemoteToken:
        token = await self._tokens()
        if token is None:
            raise HolderPaused(
                f"{self.server!r} has no stored sign-in; sign in to it in a chat",
                PAUSED_SIGN_IN_REQUIRED,
            )
        if token.expired(time.time()):
            raise HolderPaused(
                f"the stored sign-in for {self.server!r} has expired; use the server in a "
                "chat to renew it, then subscribe again",
                PAUSED_SIGN_IN_REQUIRED,
            )
        return token

    async def _run(self) -> None:
        import aiohttp

        from kiro_crew.link_unfurl import UnfurlRejected

        delay = self._reconnect_delay
        try:
            while self._holders:
                retry_token = False
                self._went_live = False
                try:
                    await self._session_once(aiohttp)
                except HolderPaused as paused:
                    if await self._pause_all(str(paused), paused.code):
                        return
                    # A pause that could not be saved is tried again on the next connect.
                    self.last_failure = "a pause could not be saved"
                except _SessionEnded:
                    self.last_failure = "the server ended the MCP session"
                    if self._went_live:
                        # A session that ran was ended (idle, lifetime): start again
                        # at once. One that never went live backs off below.
                        self._gap_pending = True
                        delay = self._reconnect_delay
                        continue
                except _Unauthorized:
                    used = self._token.revision if self._token is not None else ""
                    fresh = await self._tokens()
                    if fresh is None or fresh.revision == used:
                        if await self._pause_all(
                            f"{self.server!r} did not accept the stored sign-in; sign in to it "
                            "in a chat, then subscribe again",
                            PAUSED_SIGN_IN_REQUIRED,
                        ):
                            return
                    else:
                        retry_token = True
                except _Throttled as exc:
                    self.last_failure = str(exc)
                    self._retry_floor = max(self._retry_floor, exc.wait)
                except (
                    OSError,
                    ConnectionError,
                    asyncio.TimeoutError,
                    ValueError,
                    # A dropped connection or a cut response body (aiohttp's own
                    # error types are none of the above).
                    aiohttp.ClientError,
                    # A lookup that failed for a moment (no network after a wake)
                    # must not pause: the subscribe already vetted this url.
                    UnfurlRejected,
                ) as exc:
                    self.last_failure = bound_reason(str(exc) or type(exc).__name__)
                    logger.info(
                        "remote holder on %r lost its session: %s",
                        _log_safe_identifier(self.server),
                        type(exc).__name__,
                    )
                except Exception as exc:  # noqa: BLE001 - a fault pauses, never ends silently
                    if await self._pause_all(
                        bound_reason(f"the remote holder failed: {type(exc).__name__}")
                    ):
                        return
                self._gap_pending = True
                if self._went_live:
                    delay = self._reconnect_delay
                # A server's Retry-After is a floor the ordinary backoff never undercuts.
                wait, self._retry_floor = max(delay, self._retry_floor), 0.0
                if not retry_token:
                    await asyncio.sleep(wait)
                    delay = min(delay * 2, RECONNECT_DELAY_MAX_SECS)
        finally:
            self._live.clear()

    async def _session_once(self, aiohttp: Any) -> None:
        self._session_id = ""
        self._protocol_version = ""
        self._upstream.clear()
        self._kick.clear()
        self._listening.clear()
        self._token = await self._read_token()
        # One vet per connect; each client session gets its own pinned connector.
        make_connector = await self._connector(self.url)
        self._make_connector = make_connector
        posts = aiohttp.ClientSession(connector=make_connector())
        stream: Any = None
        self._posts = posts
        listen: Optional[asyncio.Task[None]] = None
        pinger: Optional[asyncio.Task[None]] = None
        kicked: Optional[asyncio.Task[bool]] = None
        try:
            stream = aiohttp.ClientSession(connector=make_connector())
            await self._initialize()
            listen = asyncio.create_task(self._listen(stream))
            # Live only once the listen stream is open: notifications arrive there alone.
            ready = asyncio.create_task(self._listening.wait())
            try:
                await asyncio.wait(
                    {listen, ready},
                    timeout=REQUEST_TIMEOUT_SECS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                ready.cancel()
            if listen.done():
                await listen
                raise ConnectionError("the listen stream ended before it opened")
            if not self._listening.is_set():
                raise asyncio.TimeoutError("the listen stream did not open")
            # Until every ref is confirmed: a holder may attach while these await.
            tried: set[str] = set()
            while pending := [uri for uri in self._refs if uri not in tried]:
                for uri in pending:
                    tried.add(uri)
                    reply = await self.request("resources/subscribe", {"uri": uri})
                    if "error" in reply:
                        await self._refuse_uri(uri, reply)
                    elif "result" in reply:
                        self._upstream.add(uri)
                    else:
                        raise ConnectionError("resource subscribe reply did not contain a result")
            for holder in list(self._holders):
                if not holder._uris and not holder._awaiting:
                    # A restored holder whose every URI was refused keeps no pin.
                    if await holder._paused(f"{self.server!r} refused every subscription", ""):
                        self._holders.discard(holder)
            if not self._holders:
                self._on_empty(self)
                return
            self.last_failure = ""
            self._went_live = True
            self._live.set()
            if self._gap_pending:
                self._gap_pending = False
                for holder in list(self._holders):
                    if holder._uris:
                        holder._listener.on_gap(list(holder._uris))
            pinger = asyncio.create_task(self._ping_loop())
            kicked = asyncio.create_task(self._kick.wait())
            done, _ = await asyncio.wait(
                {listen, pinger, kicked}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is not kicked:
                    await task
            if kicked in done:
                raise ConnectionError("the session was restarted to re-subscribe")
            raise ConnectionError("the listen stream ended")
        finally:
            self._live.clear()
            self._posts = None
            self._make_connector = None
            children = [t for t in (listen, pinger, kicked) if t is not None]
            for child in children:
                if not child.done():
                    child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            if self._session_id:
                await self._end_upstream(posts)
            await posts.close()
            if stream is not None:
                await stream.close()

    async def _end_upstream(self, posts: Any) -> None:
        """DELETE the session so the server frees its slot at once; best effort."""
        try:
            async with posts.delete(
                self.url,
                headers=self._headers(accept="application/json"),
                allow_redirects=False,
                timeout=_timeout(5.0),
            ):
                pass
        except Exception:  # noqa: BLE001 - the server ends an idle session itself
            pass

    async def _initialize(self) -> None:
        reply = await self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": CLIENT_NAME, "version": "1"},
            },
        )
        if "error" in reply:
            raise HolderPaused(bound_reason(f"{self.server!r} refused initialize"))
        result = reply.get("result")
        version = result.get("protocolVersion") if isinstance(result, dict) else None
        if version not in SUPPORTED_PROTOCOL_VERSIONS:
            raise HolderPaused(
                bound_reason(
                    f"{self.server!r} chose an MCP protocol version the holder does not speak"
                ),
                PAUSED_NOT_SUBSCRIBABLE,
            )
        self._protocol_version = str(version)
        capabilities = result.get("capabilities") if isinstance(result, dict) else None
        resources = capabilities.get("resources") if isinstance(capabilities, dict) else None
        if not (isinstance(resources, dict) and resources.get("subscribe")):
            raise HolderPaused(
                f"{self.server!r} does not declare resources.subscribe", PAUSED_NOT_SUBSCRIBABLE
            )
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def _listen(self, stream: Any) -> None:
        async with stream.get(
            self.url,
            headers=self._headers(accept="text/event-stream"),
            allow_redirects=False,
            timeout=_timeout(None),
        ) as resp:
            if resp.status == 405:
                raise HolderPaused(
                    f"{self.server!r} offers no listen stream (GET answered 405)",
                    PAUSED_NOT_SUBSCRIBABLE,
                )
            self._check_status(resp.status, resp.headers)
            if not resp.headers.get("Content-Type", "").startswith("text/event-stream"):
                raise HolderPaused(
                    f"{self.server!r} answered the listen request without an event stream",
                    PAUSED_NOT_SUBSCRIBABLE,
                )
            self._listening.set()
            async for msg in _sse_messages(resp.content):
                await self._dispatch(msg)

    async def _ping_loop(self) -> None:
        while True:
            await asyncio.sleep(self._ping_interval)
            # Re-read first: a refresh the engine wrote rides this ping (§4.11.4).
            self._token = await self._read_token()
            await self.request("ping")

    async def _dispatch(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        msg_id = msg.get("id")
        if method == "notifications/resources/updated":
            params = msg.get("params")
            uri = params.get("uri") if isinstance(params, dict) else None
            if isinstance(uri, str):
                for holder in list(self._refs.get(uri, ())):
                    holder._listener.on_update(uri)
                pending = self._pending.get(uri)
                if pending:
                    for holder in pending:
                        pending[holder] = True
            return
        if method is None or msg_id is None:
            return
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
        if method == "ping":
            answer["result"] = {}
        else:
            # Roots, sampling, elicitation: no person to ask, so decline.
            answer["error"] = {"code": -32601, "message": "not supported"}
        try:
            await self._answer_server(answer)
        except Exception as exc:  # noqa: BLE001 - an unanswered server request is the server's wait
            logger.info("remote holder: could not answer a server request: %s", type(exc).__name__)

    async def _answer_server(self, answer: dict[str, Any]) -> None:
        """POST *answer* on a connection of its own.

        The request may have arrived on the response stream of a POST that holds
        the request session's only pinned connection, and the server may hold that
        response until it is answered.
        """
        import aiohttp

        make_connector = self._make_connector
        if make_connector is None:
            return
        async with aiohttp.ClientSession(connector=make_connector()) as session:
            async with session.post(
                self.url,
                data=json.dumps(answer),
                headers=self._headers(accept="application/json, text/event-stream"),
                allow_redirects=False,
                timeout=_timeout(REQUEST_TIMEOUT_SECS),
            ) as resp:
                self._check_status(resp.status, resp.headers)

    async def _refuse_uri(self, uri: str, reply: dict[str, Any]) -> None:
        """Record that the server will not hold *uri*; a ref goes only once its refusal is saved."""
        reason = bound_reason(f"{self.server!r} refused the subscribe")
        holders = self._refs.get(uri, set())
        for holder in list(holders):
            if not await holder._refused(uri, reason):
                raise ConnectionError("could not persist a refused resource subscription")
            holders.discard(holder)
        if not holders:
            self._refs.pop(uri, None)

    async def _pause_all(self, reason: str, code: str = "") -> bool:
        """Pause every holder on the link; whether all of them saved it.

        A holder whose pause was saved leaves the link. One that could not save
        it stays, and the run loop connects again, which tries the pause again.
        """
        self.paused_reason = bound_reason(reason)
        self.paused_code = code
        for holder in list(self._holders):
            if await holder._paused(self.paused_reason, code):
                self._holders.discard(holder)
                for uri in holder._uris:
                    refs = self._refs.get(uri)
                    if refs is not None:
                        refs.discard(holder)
                        if not refs:
                            del self._refs[uri]
        logger.warning(
            "remote holder on %r paused: %s", _log_safe_identifier(self.server), code or "fault"
        )
        if self._holders:
            return False
        # A paused link serves no one: the next subscribe on this url starts a new one.
        self._on_empty(self)
        return True

    async def close(self) -> None:
        joins = list(self._joins)
        for join in joins:
            join.cancel()
        await asyncio.gather(*joins, return_exceptions=True)
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._live.clear()


def _timeout(total: Optional[float]) -> Any:
    import aiohttp

    return aiohttp.ClientTimeout(total=total, sock_read=None if total is None else total)


#: Live links by :func:`link_key`. One per (url, sign-in) in this process.
_LINKS: dict[str, _RemoteLink] = {}


def _forget(link: _RemoteLink) -> None:
    if _LINKS.get(link.key) is link:
        del _LINKS[link.key]


class RemoteResourceHolder:
    """One session's subscriptions on one remote server (§4.11.2)."""

    def __init__(
        self,
        target: RemoteTarget,
        listener: HolderListener,
        *,
        sign_in: str,
        tokens: TokenReader,
        connector: ConnectorFactory,
        uris: tuple[str, ...] = (),
        resumed: bool = False,
        awaiting_subscribe: bool = False,
        ping_interval_secs: float = PING_INTERVAL_SECS,
        reconnect_delay_secs: float = RECONNECT_DELAY_SECS,
    ) -> None:
        self.target = target
        self._listener = listener
        self._uris: list[str] = list(uris)
        self._resumed = resumed
        #: Started for a subscribe that lands once it is live: holding nothing
        #: until then is expected, so it is not paused for an empty URI list.
        self._awaiting = awaiting_subscribe
        self._sign_in = sign_in
        self._tokens = tokens
        self._connector = connector
        self._ping_interval = ping_interval_secs
        self._reconnect_delay = reconnect_delay_secs
        self._link: Optional[_RemoteLink] = None
        self.paused_reason = ""
        self.paused_code = ""

    @property
    def uris(self) -> list[str]:
        return list(self._uris)

    @property
    def is_live(self) -> bool:
        return self._link is not None and self._link.is_live and not self.paused_reason

    def start(self) -> None:
        key = link_key(self.target.url, self._sign_in)
        link = _LINKS.get(key)
        if link is None:
            link = _RemoteLink(
                key,
                self.target.url,
                self.target.server,
                self._tokens,
                self._connector,
                ping_interval_secs=self._ping_interval,
                reconnect_delay_secs=self._reconnect_delay,
                on_empty=_forget,
            )
            _LINKS[key] = link
        self._link = link
        link.attach(self)

    async def wait_ready(self, timeout: float) -> None:
        link = self._link
        if link is None:
            raise HolderPaused("the remote holder was not started")
        if not link.is_live and not self.paused_reason:
            await link.wait_live(timeout)
        if self.paused_reason:
            raise HolderPaused(self.paused_reason, self.paused_code)
        if not link.is_live:
            waited = f"the remote holder did not connect within {timeout:g}s"
            raise HolderPaused(
                bound_reason(f"{waited}: {link.last_failure}" if link.last_failure else waited)
            )

    async def subscribe(self, uri: str) -> dict[str, Any]:
        link = self._link
        if link is None or not self.is_live:
            raise HolderNotLive("the remote holder has no live session")
        import aiohttp

        try:
            reply = await link.subscribe(self, uri)
        except (
            _SessionEnded,
            _Throttled,
            _Unauthorized,
            aiohttp.ClientError,
            # A redirect on a live link: the caller gets a connection failure, which
            # the service settles like any other; the next connect pauses the link.
            HolderPaused,
        ) as exc:
            raise ConnectionError(str(exc) or type(exc).__name__) from exc
        if "result" in reply:
            self._awaiting = False
            if uri not in self._uris:
                self._uris.append(uri)
        return reply

    async def unsubscribe(self, uri: str) -> None:
        if uri not in self._uris:
            return
        self._uris.remove(uri)
        if self._link is not None:
            await self._link.release(self, uri)

    async def close(self) -> None:
        link, self._link = self._link, None
        if link is not None:
            await link.detach(self)

    async def _paused(self, reason: str, code: str) -> bool:
        """Save a whole-holder pause; whether it was saved."""
        if not await self._listener.on_paused(reason, list(self._uris)):
            return False
        self.paused_reason = reason
        self.paused_code = code
        return True

    async def _refused(self, uri: str, reason: str) -> bool:
        """Save a refused URI and stop tracking it; whether it was saved."""
        if not await self._listener.on_refused(uri, reason):
            return False
        if uri in self._uris:
            self._uris.remove(uri)
        return True


# -- production adapters --------------------------------------------------------

#: SEL label for each vault read of a remote holder, in ``hooks._AUDIT_ONLY_READ_IDS``.
TOKEN_READ_ID = "resource_holder_http.kas_grant"


@dataclass(frozen=True)
class RemoteEntry:
    """A session's ``url`` entry for one server, as its agent spec declares it."""

    url: str
    #: Empty when the holder can serve it; else why not (``transport_unsupported``).
    unsupported: str = ""
    #: The agent and work directory the entry was resolved for, so a restore can
    #: check that the session still has it before dialing out.
    agent: str = ""
    work_dir: str = ""


def classify_entry(spec: Any) -> Optional[RemoteEntry]:
    """The :class:`RemoteEntry` for an ``mcpServers`` value, ``None`` when it is not a url entry."""
    if not isinstance(spec, dict):
        return None
    url = spec.get("url")
    if not isinstance(url, str) or not url:
        return None
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    loopback = host in ("localhost", "127.0.0.1", "::1")
    if spec.get("type") == "sse":
        why = "it is an SSE server; only Streamable HTTP servers can be subscribed"
    elif parts.scheme not in ("http", "https") or not host:
        why = "its url is not an http(s) url"
    elif parts.scheme == "http" and not loopback:
        why = "its url is plain http to a host that is not loopback"
    elif spec.get("headers"):
        why = "its entry sets headers; only a server signed in through a chat can be subscribed"
    elif not url.isascii():
        why = "its url is not ASCII"
    else:
        why = ""
    return RemoteEntry(url=url, unsupported=why)


def sign_in_key(url: str) -> str:
    """What identifies the sign-in a holder presents on *url*: the engine's connection hash."""
    from kiro_crew.mcp_grant_kas import kas_connection_hash

    return kas_connection_hash(url)


def _read_vault_token(url: str) -> Optional[RemoteToken]:
    """The stored sign-in for *url* from the KAS grant vault. Blocking.

    Read only; audited per read and fail closed: a read whose ``success`` audit
    cannot be recorded returns nothing.
    """
    from kiro_crew import hooks
    from kiro_crew.agent_sdk.remote_mcp_grant import grant_entry, sign_in_held_apart
    from kiro_crew.mcp_grant_kas import (
        kas_grant_revisions,
        kas_saved_sign_in_names,
        persistence_enabled,
    )

    if not persistence_enabled():
        return None
    # An engine signing in to this server afresh keeps the saved sign-in out of
    # its own reads; the holder does not present it either.
    if sign_in_held_apart(list(kas_saved_sign_in_names(url))):
        return None
    # Names only, nothing decrypted. Two stored sign-ins for one url (a legacy
    # ``tokens`` beside a ``kiro-path-tokens``) may be two accounts, and which one
    # a session's engine reads is not known here, so neither is presented.
    stored = list(kas_grant_revisions(url))
    if len(stored) > 1:
        logger.warning("remote holder: two stored sign-ins for one server; presenting neither")
        return None
    for name in stored:
        try:
            found = grant_entry(name)
        except Exception:  # noqa: BLE001 - an unreadable vault is "no sign-in"
            hooks.emit_internal_read_audit(TOKEN_READ_ID, "unreadable")
            return None
        if found is None:
            continue
        if not hooks.emit_internal_read_audit(TOKEN_READ_ID, "success"):
            return None
        value, revision = found
        try:
            doc = json.loads(value)
        except ValueError:
            return None
        access = doc.get("access_token") if isinstance(doc, dict) else None
        if not isinstance(access, str) or not access:
            return None
        expires = doc.get("expires_at")
        expires_ms = (
            int(expires) if isinstance(expires, (int, float)) and math.isfinite(expires) else 0
        )
        return RemoteToken(access_token=access, expires_at_ms=expires_ms, revision=revision)
    hooks.emit_internal_read_audit(TOKEN_READ_ID, "missing")
    return None


def vault_token_reader(url: str) -> TokenReader:
    async def read() -> Optional[RemoteToken]:
        return await asyncio.to_thread(_read_vault_token, url)

    return read


async def vetted_connector(url: str) -> Callable[[], Any]:
    """Vet *url* as remote discovery vets it; a maker of connectors pinned to the result."""
    from kiro_crew.link_unfurl import pinned_connector, vet_unfurl_url

    vetted = await asyncio.wait_for(
        asyncio.to_thread(vet_unfurl_url, url, allow_any_port=True, allow_private=True),
        REQUEST_TIMEOUT_SECS,
    )
    return lambda: pinned_connector(vetted)


def _session_binding(provider: Any) -> tuple[str, str, str]:
    """(agent, work directory, backend) a live session runs with.

    A dashboard session's provider wraps the process that serves it: an
    ``AcpClient`` before start, an ``AcpSessionProvider`` once the runtime is up,
    whose agent and ``cwd`` are this session's own even on a shared runtime.
    """
    inner = getattr(provider, "client", provider)
    runtime = getattr(inner, "_runtime", None)
    agent = next(
        (
            name
            for name in (
                getattr(inner, "_session_agent", ""),
                getattr(inner, "_agent", ""),
                getattr(runtime, "_agent", ""),
            )
            if isinstance(name, str) and name
        ),
        "",
    )
    cwd = getattr(inner, "cwd", "")
    work_dir = cwd if isinstance(cwd, str) and cwd else str(getattr(inner, "_work_dir", "") or "")
    backend = getattr(inner, "backend", "")
    return agent, work_dir, backend if isinstance(backend, str) else ""


def stored_entry(
    agent: str, server: str, work_dir: str, session_key: str = ""
) -> Optional[RemoteEntry]:
    """*server*'s url entry for a session running as *agent* in *work_dir*. Blocking.

    The effective element, as the session's engine is given it: project trust,
    the ``tools`` allowlist and switch-offs applied. ``None`` when there is none.
    """
    from kiro_crew.agent_sdk.agent_specs import session_mcp_server_is_disabled
    from kiro_crew.agent_sdk.remote_mcp_grant import session_remote_element

    entry = classify_entry(session_remote_element(agent, server, work_dir=work_dir or None))
    if entry is None:
        return None
    if session_mcp_server_is_disabled(
        server, agent, work_dir=work_dir or None, session_key=session_key
    ):
        return None
    return RemoteEntry(url=entry.url, unsupported=entry.unsupported, agent=agent, work_dir=work_dir)


def entry_for_provider(provider: Any, server: str, session_key: str = "") -> Optional[RemoteEntry]:
    """*server*'s url entry for a live session, as its engine is given it. Blocking.

    ``None`` when the session runs no such entry: no agent, a stdio server, or a
    server switched off for the session. The caller then treats *server* as a
    gateway-fronted one. Only a KAS session's sign-ins are in the grant vault, so
    an entry of any other engine is unsupported.
    """
    from kiro_crew.agent_sdk.backends import ACP_BACKEND_KAS

    agent, work_dir, backend = _session_binding(provider)
    if not agent:
        return None
    entry = stored_entry(agent, server, work_dir, session_key)
    if entry is None or entry.unsupported or backend == ACP_BACKEND_KAS:
        return entry
    return RemoteEntry(
        url=entry.url,
        unsupported="this session's engine keeps no sign-in Kiro Crew can present for it",
        agent=agent,
        work_dir=work_dir,
    )
