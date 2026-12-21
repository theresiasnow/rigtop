"""Read-only client for the aprsd local API: polls the message list into a MessageBuffer."""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from loguru import logger

from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd_view import show_messages
from rigtop.sources.sse import SseEvent, StreamReader, ascii_int, iter_sse, open_event_stream

_LIMIT = 50
_API_MAJOR = "1"  # the only API version this client speaks
_NEEDED = "messages"  # capability the inbox cannot work without
MAX_BACKOFF = 60.0  # seconds; the retry delay never grows past this
MAX_BODY = 256 * 1024  # bytes of any aprsd reply that are ever read
_MAX_EXPONENT = 16  # backoff stops doubling here: 2**5000 would overflow a float
_INFO_TIMEOUT = 3.0
_EVENTS = "events"  # capability that enables the event stream; without it the inbox polls
_STREAM_TIMEOUT = 45.0  # aprsd sends a keepalive every 15 s: three missed means a dead stream
_STREAM_STABLE = 30.0  # a stream that lived this long and then dropped is a real outage
_RESYNC_MIN_GAP = 1.0  # seconds; a server asking for resyncs faster than this is misbehaving


class ApiIncompatibleError(Exception):
    """aprsd answered, but not with an API this client can use."""


@dataclass(frozen=True)
class ApiInfo:
    api_version: str
    app_version: str
    capabilities: frozenset[str]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """aprsd has no reason to redirect, and urllib would forward the bearer token to wherever
    a 3xx points (another host included). A redirect is an error instead."""

    def redirect_request(self, *args, **kwargs):
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    """No redirects and NO proxy: the default ProxyHandler would send the bearer token (and the
    rig's coordinates) of these loopback requests through HTTP(S)_PROXY or the Windows registry
    proxy. An empty ProxyHandler turns proxies off whatever the environment says."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


_OPENER = _build_opener()


def _urlopen(req: urllib.request.Request, timeout: float):
    return _OPENER.open(req, timeout=timeout)


def _status_error(code: int, what: str = "") -> OSError:
    """The one mapping from an HTTP status to our errors, for polling and streaming alike."""
    if code in (401, 403):
        return PermissionError("aprsd rejected the token (check [aprsd] token)")
    return OSError(f"aprsd {what + ' ' if what else ''}HTTP {code}")


def backoff_delay(interval: float, failures: int, cap: float = MAX_BACKOFF) -> float:
    """Seconds before the next attempt: *interval*, doubled per failure, never above *cap*
    (or *interval* itself when that is larger). The exponent is bounded, so any number of
    failures stays a finite float."""
    if failures <= 0:
        return interval
    return min(interval * 2 ** min(failures, _MAX_EXPONENT), max(cap, interval))


class AprsdError(OSError):
    """A request to aprsd did not give a usable answer (base of the four cases below)."""


class AprsdRefused(AprsdError):
    """aprsd answered with an error status: it saw the request and did not act on it."""

    def __init__(self, status: int, code: str = "", message: str = "", retry_after: str = ""):
        super().__init__(str(_status_error(status)))
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class AprsdAuthError(AprsdRefused, PermissionError):
    """401/403: the token was rejected."""


class AprsdUnreachable(AprsdError):
    """The request never reached aprsd (refused, no route, bad URL): nothing was sent."""

    def __init__(self, reason: object) -> None:
        super().__init__(f"aprsd unreachable: {reason}")
        self.reason = reason


class AprsdUncertain(AprsdError):
    """The request may have reached aprsd but the outcome is unknown: a timeout, a lost
    connection or a broken reply. A caller must not claim "not sent"/"not changed"."""

    def __init__(self, text: str, *, timed_out: bool = False) -> None:
        super().__init__(text)
        self.timed_out = timed_out


class AprsdBodyError(ValueError):
    """aprsd answered 2xx but the body is not JSON we can read (or is too large)."""


def _json_error(raw: bytes) -> tuple[str, str]:
    """(code, message) from an aprsd `{"error": {...}}` body, ("", "") if unreadable."""
    try:
        err = json.loads(raw).get("error", {})
        return str(err.get("code", "")), str(err.get("message", ""))
    except ValueError, AttributeError, RecursionError:
        return "", ""


def _read_capped(resp) -> bytes:
    """Read at most MAX_BODY bytes; a longer body is an AprsdBodyError, a short one (fewer
    bytes than Content-Length promised) is a broken reply."""
    raw = resp.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise AprsdBodyError("aprsd reply is too large")
    promised = resp.headers.get("Content-Length", "")
    if promised.isascii() and promised.isdigit() and len(raw) < int(promised):
        raise AprsdUncertain("aprsd sent a truncated reply")
    return raw


def request_json(
    method: str,
    url: str,
    token: str,
    path: str,
    payload: dict | None = None,
    timeout: float = 5.0,
    *,
    lenient: bool = False,
) -> object:
    """The one HTTP request path to aprsd: bearer token, no redirects, bounded reply, JSON.

    Returns the decoded body (None when *lenient* and a 2xx body cannot be read). Raises only
    AprsdRefused (a PermissionError subclass for 401/403), AprsdUnreachable, AprsdUncertain or
    AprsdBodyError, so every caller can tell "aprsd did not act" from "unknown" from "bad body".
    """
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    try:
        req = urllib.request.Request(
            f"{url.rstrip('/')}{path}", data=data, method=method, headers=headers
        )
    except ValueError as e:  # a URL urllib cannot parse: nothing was sent
        raise AprsdUnreachable(e) from e
    try:
        with _urlopen(req, timeout=timeout) as resp:
            raw = _read_capped(resp)
    except urllib.error.HTTPError as e:
        try:
            code, msg = _json_error(e.read(MAX_BODY))
        except OSError, http.client.HTTPException:
            code, msg = "", ""
        cls = AprsdAuthError if e.code in (401, 403) else AprsdRefused
        raise cls(e.code, code, msg, e.headers.get("Retry-After", "")) from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionResetError | ConnectionAbortedError | BrokenPipeError):
            raise AprsdUncertain(f"aprsd connection lost ({e.reason})") from e
        raise AprsdUnreachable(e.reason) from e
    except TimeoutError as e:
        raise AprsdUncertain("aprsd did not answer in time", timed_out=True) from e
    except http.client.HTTPException as e:  # bad status line, truncated or malformed reply
        raise AprsdUncertain(f"aprsd sent a broken reply ({type(e).__name__})") from e
    except AprsdBodyError:  # too large to read
        if lenient:
            return None
        raise
    except AprsdError:  # already one of ours (a truncated reply)
        raise
    except OSError as e:
        raise AprsdUncertain(f"aprsd connection lost ({e})") from e
    try:
        return json.loads(raw)
    except ValueError, RecursionError:
        if lenient:
            return None
        raise AprsdBodyError("aprsd reply is not valid JSON") from None


def get_json(url: str, token: str, path: str, timeout: float) -> object:
    """GET *path* and decode JSON. Raises PermissionError, OSError or ValueError."""
    return request_json("GET", url, token, path, timeout=timeout)


def _rev(m: dict) -> int:
    try:
        return int(m.get("rev", 0))
    except TypeError, ValueError:
        return 0


def fetch_info(
    url: str, token: str, timeout: float = _INFO_TIMEOUT, needed: str | None = _NEEDED
) -> ApiInfo:
    """GET /v1 and check it is an API this client can use.

    Raises ApiIncompatibleError for another major version or a missing *needed*
    capability (None: any); OSError, ValueError or TypeError when aprsd cannot be read.
    """
    body = get_json(url, token, "/v1", timeout)
    if not isinstance(body, dict):
        raise TypeError("unexpected aprsd response")
    version = body.get("api_version")
    caps = body.get("capabilities")
    if not isinstance(version, str) or not isinstance(caps, list):
        raise TypeError("unexpected aprsd response")
    info = ApiInfo(
        api_version=version,
        app_version=str(body.get("app_version", "")),
        capabilities=frozenset(c for c in caps if isinstance(c, str)),
    )
    if info.api_version != _API_MAJOR:
        raise ApiIncompatibleError(
            f"aprsd API v{info.api_version} is not supported (rigtop needs v{_API_MAJOR})"
        )
    if needed is not None and needed not in info.capabilities:
        raise ApiIncompatibleError(f"aprsd has no '{needed}' capability")
    return info


def fetch_messages(url: str, token: str, timeout: float = 5.0) -> list[dict]:
    """GET /v1/messages, oldest first. Raises OSError, ValueError or TypeError on failure.

    (The inbox itself orders by `created`, see AprsdInbox._render, so that snapshots and
    events share one ordering authority.)"""
    body = get_json(url, token, f"/v1/messages?limit={_LIMIT}", timeout)
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        raise TypeError("unexpected aprsd response")
    return [m for m in reversed(msgs) if isinstance(m, dict)]  # API is newest first


@dataclass(frozen=True)
class SendResult:
    ok: bool
    text: str  # one line for the user


def _error_text(e: AprsdRefused) -> str:
    """Turn an aprsd error response into one honest line."""
    code, msg = e.code, e.message
    detail = (f"{code}: {msg}" if code and msg else code or msg or f"HTTP {e.status}")[:200]
    if e.status in (401, 403):
        return "Not sent: aprsd rejected the token (check [aprsd] token)"
    if e.status == 429:
        retry = e.retry_after
        return f"Not sent: rate limited{f', retry in {retry}s' if retry else ''}"
    if e.status == 502:
        return f"Not sent: transmit failed ({detail})"
    return f"Not sent: {detail}"


def send_message(url: str, token: str, dest: str, text: str, timeout: float = 10.0) -> SendResult:
    """POST /v1/messages on the aprs-is route. Never raises; says exactly what happened."""
    payload = {
        "dest": dest,
        "text": text,
        "route": "aprs-is",
        "client_ref": f"rigtop-{uuid.uuid4().hex[:12]}",
    }
    try:
        request_json("POST", url, token, "/v1/messages", payload, timeout, lenient=True)
    except AprsdRefused as e:
        return SendResult(False, _error_text(e))
    except AprsdUnreachable as e:
        return SendResult(False, f"Not sent: aprsd unreachable ({e.reason})")
    except AprsdUncertain as e:
        if e.timed_out:
            return SendResult(False, "aprsd did not answer in time: the message may have been sent")
        return SendResult(False, f"aprsd connection lost: the message may have been sent ({e})")
    except Exception as e:  # nothing from aprsd may take the TUI down
        logger.warning("aprsd send failed unexpectedly ({})", type(e).__name__)
        return SendResult(False, "aprsd client error: the message may have been sent")
    return SendResult(True, f"→ {dest}: {text}")


class AprsdInbox:
    """Background client that keeps *buffer* in step with aprsd's message list.

    Never raises into the UI: every failure becomes a status line under the last good
    messages (marked stale, with its age), and retries back off up to MAX_BACKOFF. With the
    `events` capability it follows GET /v1/events after each snapshot; a stream that cannot
    be kept up falls back to polling (data stays fresh) and is retried with its own backoff.
    """

    def __init__(
        self,
        url: str,
        token: str,
        buffer: MessageBuffer,
        interval: float = 3.0,
        send=send_message,
    ) -> None:
        self._url = url
        self._token = token
        self._buffer = buffer
        self._interval = interval
        self._send = send
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.info: ApiInfo | None = None  # set once GET /v1 passed the compatibility check
        self._incompatible: str = ""  # why this aprsd cannot be used, "" when fine
        self._failures = 0  # snapshot/poll failures and dropped healthy streams
        self._last_ok: float | None = None  # monotonic time of the last contact
        self._msgs: dict[str, dict] = {}  # id -> message: the snapshot plus events, newest _LIMIT
        self._last_id = 0  # highest event id seen or implied by a snapshot rev
        self._retry_hint = 0.0  # stream reconnect delay suggested by the server's `retry:`
        self._stream_failures = 0  # streams that failed before proving stable
        self._stream_retry_at = 0.0  # monotonic time before which no stream is attempted
        self._last_resync = float("-inf")
        self._stream: StreamReader | None = None  # the open event stream, if any
        self._stream_lock = threading.Lock()

    def next_delay(self) -> float:
        """Seconds to wait before the next poll: the interval, doubled per failure, capped."""
        return backoff_delay(self._interval, self._failures)

    def _stream_delay(self) -> float:
        """Seconds before the next stream attempt after a stream that never proved stable."""
        grown = min(backoff_delay(self._interval, self._stream_failures), MAX_BACKOFF)
        return max(grown, min(self._retry_hint, MAX_BACKOFF))

    def send(self, dest: str, text: str) -> SendResult:
        """Send through aprsd, unless GET /v1 showed it is not an API we speak."""
        if self._incompatible:
            return SendResult(False, f"Not sent: {self._incompatible}")
        return self._send(self._url, self._token, dest, text)

    def poll_once(self) -> None:
        """One snapshot attempt. Never raises."""
        try:
            if self.info is None:
                info = fetch_info(self._url, self._token)
                self.info = info
                self._incompatible = ""
            msgs = fetch_messages(self._url, self._token)
        except ApiIncompatibleError as e:
            self._incompatible = str(e)
            self._fail(str(e))
            return
        except (OSError, ValueError, TypeError, RecursionError) as e:  # PermissionError: OSError
            self._fail(str(e) or type(e).__name__)
            return
        except Exception as e:  # a poller that dies silently is worse than a noisy one
            logger.exception("aprsd poll crashed")
            self._fail(f"aprsd client error ({type(e).__name__})")
            return
        if self._stop.is_set():
            return
        self._failures = 0
        self._last_ok = time.monotonic()
        self._apply_snapshot(msgs)

    def _apply_snapshot(self, msgs: list[dict], resume_from: int | None = None) -> None:
        self._msgs = {str(m["id"]): m for m in msgs if m.get("id") is not None}
        if resume_from is not None:
            self._last_id = resume_from  # the server's word, even if lower than what we held
        else:
            self._last_id = max([self._last_id, *(_rev(m) for m in msgs)])
        self._render()

    def _render(self) -> None:
        """Show the newest messages, oldest first, in the Messages panel.

        This is the one ordering authority: by `created` (ISO 8601 UTC, so the strings sort),
        then id (UUIDv7, time-ordered). It also bounds the store to the newest _LIMIT.
        """
        rows = sorted(self._msgs.values(), key=lambda m: (str(m.get("created", "")), str(m["id"])))
        if len(rows) > _LIMIT:
            rows = rows[-_LIMIT:]
            self._msgs = {str(m["id"]): m for m in rows}
        show_messages(self._buffer, rows)

    def _can_stream(self) -> bool:
        return (
            self.info is not None
            and _EVENTS in self.info.capabilities
            and time.monotonic() >= self._stream_retry_at
        )

    def _register_stream(self, reader: StreamReader) -> None:
        with self._stream_lock:
            self._stream = reader

    def _open_stream(self) -> StreamReader:
        reader = open_event_stream(
            self._url,
            "/v1/events",
            {
                "Authorization": f"Bearer {self._token}",
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "Last-Event-ID": str(self._last_id),
            },
            self._stop,
            _STREAM_TIMEOUT,
            on_open=self._register_stream,
        )
        if reader.status != 200:
            raise _status_error(reader.status, "events")
        if "text/event-stream" not in reader.headers.get("content-type", ""):
            raise OSError("aprsd /v1/events is not an event stream")
        return reader

    def _close_stream(self) -> None:
        """Called by the worker thread, which owns the socket, when a stream is over."""
        with self._stream_lock:
            reader, self._stream = self._stream, None
        if reader is not None:
            reader.close()

    def _follow_events(self) -> None:
        """Read events until the stream ends or fails. Never raises."""
        opened_at: float | None = None
        try:
            resp = self._open_stream()
            opened_at = time.monotonic()
            self._buffer.set_status("")
            for item in iter_sse(resp):
                if self._stop.is_set():
                    return
                self._last_ok = time.monotonic()
                if item is None:
                    continue
                if isinstance(item, float):
                    self._retry_hint = item
                    continue
                self._on_event(item)
            raise OSError("aprsd closed the event stream")
        except (OSError, ValueError, TypeError, RecursionError, http.client.HTTPException) as e:
            self._stream_ended(opened_at, str(e) or type(e).__name__)
        except Exception as e:  # a follower that dies silently is worse than a noisy one
            logger.exception("aprsd event stream crashed")
            self._stream_ended(opened_at, f"aprsd client error ({type(e).__name__})")
        finally:
            self._close_stream()

    def _stream_ended(self, opened_at: float | None, reason: str) -> None:
        if self._stop.is_set():
            return
        lived = time.monotonic() - opened_at if opened_at is not None else 0.0
        if lived >= _STREAM_STABLE:
            # A healthy stream dropped (aprsd stopped, network gone): live data stops, so show
            # the stale marker and back off like any other outage.
            self._stream_failures = 0
            self._fail(reason)
            return
        # The stream never proved stable (stream limit, a proxy that buffers, an endpoint the
        # server does not really offer). Snapshots still work, so keep polling and try the
        # stream again later, with its own growing delay; re-read GET /v1 in case it changed.
        self._stream_failures += 1
        delay = self._stream_delay()
        self._stream_retry_at = time.monotonic() + delay
        self.info = None
        logger.warning(
            "aprsd event stream unavailable ({}); polling, retry in {:.0f}s", reason, delay
        )

    def _on_event(self, ev: SseEvent) -> None:
        if ev.event == "resync":
            # The server could not replay everything after our id (history too short, restart,
            # or our id is from the future): list again, then go on from the id it names.
            now = time.monotonic()
            if now - self._last_resync < _RESYNC_MIN_GAP:
                raise OSError("aprsd keeps asking for a resync")
            self._last_resync = now
            msgs = fetch_messages(self._url, self._token)
            self._apply_snapshot(msgs, ascii_int(ev.id))
            return
        n = ascii_int(ev.id)
        if n is not None:
            self._last_id = max(self._last_id, n)
        if ev.event not in ("message.created", "message.updated"):
            return  # route.changed and anything newer: additive, not ours yet
        try:
            msg = json.loads(ev.data)
        except ValueError:
            logger.debug("aprsd: skipping an event with malformed data")
            return
        if not isinstance(msg, dict) or msg.get("id") is None:
            return
        old = self._msgs.get(str(msg["id"]))
        if old is not None and 0 < _rev(msg) < _rev(old):
            return  # a replayed older state must not replace a newer one from a snapshot
        self._msgs[str(msg["id"])] = msg
        self._render()

    def _fail(self, reason: str) -> None:
        logger.debug("aprsd poll failed: {}", reason)
        if self._stop.is_set():
            return
        self.info = None  # re-read GET /v1 next time: the service may have been replaced
        self._failures += 1
        self._buffer.set_status(reason, last_ok=self._last_ok)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="aprsd-inbox", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        """Ask the worker to stop. A request in flight ends within its own timeout; an open
        event stream is woken at once (the worker closes its own socket)."""
        self._stop.set()
        with self._stream_lock:
            reader = self._stream
        if reader is not None:
            reader.wake()
        if wait > 0 and self._thread is not None:
            self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()  # info + snapshot; also the whole job when events are not offered
            if self._failures == 0 and self._can_stream() and not self._stop.is_set():
                self._follow_events()  # blocks until the stream ends or fails
            self._stop.wait(self.next_delay())
