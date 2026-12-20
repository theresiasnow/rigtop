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
from rigtop.sources.sse import SseEvent, StreamReader, ascii_int, iter_sse, open_event_stream

_LIMIT = 50
_API_MAJOR = "1"  # the only API version this client speaks
_NEEDED = "messages"  # capability the inbox cannot work without
_MAX_BACKOFF = 60.0  # seconds; the retry delay never grows past this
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


_OPENER = urllib.request.build_opener(_NoRedirect)


def _urlopen(req: urllib.request.Request, timeout: float):
    return _OPENER.open(req, timeout=timeout)


def _status_error(code: int, what: str = "") -> OSError:
    """The one mapping from an HTTP status to our errors, for polling and streaming alike."""
    if code in (401, 403):
        return PermissionError("aprsd rejected the token (check [aprsd] token)")
    return OSError(f"aprsd {what + ' ' if what else ''}HTTP {code}")


def _get_json(url: str, token: str, path: str, timeout: float) -> object:
    """GET *path* and decode JSON. Raises PermissionError, OSError or ValueError."""
    req = urllib.request.Request(
        f"{url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with _urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        raise _status_error(e.code) from e
    except urllib.error.URLError as e:
        raise OSError(f"aprsd unreachable: {e.reason}") from e
    except http.client.HTTPException as e:  # truncated or malformed reply
        raise OSError(f"aprsd sent a broken reply ({type(e).__name__})") from e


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
    body = _get_json(url, token, "/v1", timeout)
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
    body = _get_json(url, token, f"/v1/messages?limit={_LIMIT}", timeout)
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        raise TypeError("unexpected aprsd response")
    return [m for m in reversed(msgs) if isinstance(m, dict)]  # API is newest first


@dataclass(frozen=True)
class SendResult:
    ok: bool
    text: str  # one line for the user


def error_code_message(e: urllib.error.HTTPError) -> tuple[str, str]:
    """The `{"error": {"code", "message"}}` of an aprsd error response; ("", "") if unreadable."""
    try:
        err = json.load(e).get("error", {})
        return str(err.get("code", "")), str(err.get("message", ""))
    except ValueError, AttributeError, OSError:
        return "", ""


def _error_text(e: urllib.error.HTTPError) -> str:
    """Turn an aprsd error response into one honest line."""
    code, msg = error_code_message(e)
    detail = (f"{code}: {msg}" if code and msg else code or msg or f"HTTP {e.code}")[:200]
    if e.code in (401, 403):
        return "Not sent: aprsd rejected the token (check [aprsd] token)"
    if e.code == 429:
        retry = e.headers.get("Retry-After")
        return f"Not sent: rate limited{f', retry in {retry}s' if retry else ''}"
    if e.code == 502:
        return f"Not sent: transmit failed ({detail})"
    return f"Not sent: {detail}"


def send_message(url: str, token: str, dest: str, text: str, timeout: float = 10.0) -> SendResult:
    """POST /v1/messages on the aprs-is route. Never raises; says exactly what happened."""
    body = json.dumps(
        {
            "dest": dest,
            "text": text,
            "route": "aprs-is",
            "client_ref": f"rigtop-{uuid.uuid4().hex[:12]}",
        }
    ).encode()
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/messages",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with _urlopen(req, timeout=timeout):
            pass
    except urllib.error.HTTPError as e:
        return SendResult(False, _error_text(e))
    except urllib.error.URLError as e:
        return SendResult(False, f"Not sent: aprsd unreachable ({e.reason})")
    except TimeoutError:
        return SendResult(False, "aprsd did not answer in time: the message may have been sent")
    except OSError as e:
        return SendResult(False, f"aprsd connection lost: the message may have been sent ({e})")
    return SendResult(True, f"→ {dest}: {text}")


class AprsdInbox:
    """Background client that keeps *buffer* in step with aprsd's message list.

    Never raises into the UI: every failure becomes a status line under the last good
    messages (marked stale, with its age), and retries back off up to _MAX_BACKOFF. With the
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
        if self._failures == 0:
            return self._interval
        return min(self._interval * 2**self._failures, max(_MAX_BACKOFF, self._interval))

    def _stream_delay(self) -> float:
        """Seconds before the next stream attempt after a stream that never proved stable."""
        grown = min(self._interval * 2**self._stream_failures, _MAX_BACKOFF)
        return max(grown, min(self._retry_hint, _MAX_BACKOFF))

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
        self._buffer.replace_from_aprsd(rows)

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
