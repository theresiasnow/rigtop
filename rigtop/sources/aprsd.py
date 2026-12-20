"""Read-only client for the aprsd local API: polls the message list into a MessageBuffer."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

from loguru import logger

from rigtop.sinks.tui import MessageBuffer

_LIMIT = 50
_API_MAJOR = "1"  # the only API version this client speaks
_NEEDED = "messages"  # capability the inbox cannot work without
_MAX_BACKOFF = 60.0  # seconds; the retry delay never grows past this
_INFO_TIMEOUT = 3.0
_EVENTS = "events"  # capability that enables the event stream; without it the inbox polls
_STREAM_TIMEOUT = 45.0  # aprsd sends a keepalive every 15 s: three missed means a dead stream


class ApiIncompatibleError(Exception):
    """aprsd answered, but not with an API this client can use."""


@dataclass(frozen=True)
class ApiInfo:
    api_version: str
    app_version: str
    capabilities: frozenset[str]


def _get_json(url: str, token: str, path: str, timeout: float) -> object:
    """GET *path* and decode JSON. Raises PermissionError, OSError or ValueError."""
    req = urllib.request.Request(
        f"{url.rstrip('/')}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise PermissionError("aprsd rejected the token (check [aprsd] token)") from e
        raise OSError(f"aprsd HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise OSError(f"aprsd unreachable: {e.reason}") from e
    except http.client.HTTPException as e:  # truncated or malformed reply
        raise OSError(f"aprsd sent a broken reply ({type(e).__name__})") from e


def _rev(m: dict) -> int:
    try:
        return int(m.get("rev", 0))
    except TypeError, ValueError:
        return 0


def fetch_info(url: str, token: str, timeout: float = _INFO_TIMEOUT) -> ApiInfo:
    """GET /v1 and check it is an API this client can use.

    Raises ApiIncompatibleError for another major version or a missing `messages`
    capability; OSError, ValueError or TypeError when aprsd cannot be read.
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
    if _NEEDED not in info.capabilities:
        raise ApiIncompatibleError(f"aprsd has no '{_NEEDED}' capability")
    return info


def fetch_messages(url: str, token: str, timeout: float = 5.0) -> list[dict]:
    """GET /v1/messages, oldest first. Raises OSError, ValueError or TypeError on failure."""
    body = _get_json(url, token, f"/v1/messages?limit={_LIMIT}", timeout)
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        raise TypeError("unexpected aprsd response")
    return [m for m in reversed(msgs) if isinstance(m, dict)]  # API is newest first


@dataclass(frozen=True)
class SseEvent:
    id: str
    event: str
    data: str


def iter_sse(resp) -> Iterator[SseEvent | float | None]:
    """Parse a text/event-stream body (standard library only).

    Yields an SseEvent per dispatched event, a float (seconds) for a `retry:` hint, and None
    for a line that proves the peer is alive (a `: keepalive` comment or any field line), so
    the caller can tell a quiet stream from a dead one. Ends when the stream closes.
    """
    event, data, last_id = "message", [], ""
    while True:
        raw = resp.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        yield None
        if line == "":
            if data:
                yield SseEvent(last_id, event, "\n".join(data))
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
        elif name == "id" and "\0" not in value:
            last_id = value
        elif name == "retry" and value.isdigit():
            yield int(value) / 1000


class StreamReader:
    """One HTTP/1.1 response read straight off a socket, line by line (standard library only).

    Why not http.client: its buffered reader cannot be woken from another thread on every
    platform (shutdown() does not wake it on Windows; close() is deferred while it holds a
    reference), and a read timeout poisons it. Here recv() uses a short timeout, so a stop
    request is noticed within `poll` seconds everywhere, and a silent peer is declared dead
    after `idle_limit`. Handles Content-Length-less (close-delimited) and chunked bodies.
    """

    def __init__(self, sock, stop: threading.Event, idle_limit: float, poll: float = 0.5):
        self._sock = sock
        self._stop = stop
        self._idle_limit = idle_limit
        self._sock.settimeout(poll)
        self._raw = bytearray()  # bytes off the wire, not yet decoded
        self._data = bytearray()  # decoded body bytes
        self._chunked = False
        self._chunk_left = -1  # -1: expecting a size line
        self._eof = False
        self.status = 0
        self.headers: dict[str, str] = {}

    def _recv(self) -> bytes:
        idle_since = time.monotonic()
        while True:
            if self._stop.is_set():
                raise OSError("stopped")
            try:
                return self._sock.recv(4096)
            except TimeoutError:
                if time.monotonic() - idle_since > self._idle_limit:
                    raise TimeoutError("aprsd event stream went silent") from None

    def read_head(self) -> None:
        while b"\r\n\r\n" not in self._raw:
            if len(self._raw) > 65536:
                raise OSError("aprsd sent an oversized response header")
            chunk = self._recv()
            if not chunk:
                raise OSError("aprsd closed the connection before answering")
            self._raw += chunk
        head, _, rest = bytes(self._raw).partition(b"\r\n\r\n")
        self._raw = bytearray(rest)
        lines = head.decode("iso-8859-1").split("\r\n")
        parts = lines[0].split(" ", 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
            raise OSError("aprsd sent a broken reply")
        self.status = int(parts[1])
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers[name.strip().lower()] = value.strip()
        self._chunked = "chunked" in self.headers.get("transfer-encoding", "").lower()

    def _decode(self) -> bool:
        """Move complete chunk payloads from _raw to _data. False if more input is needed."""
        while True:
            if self._chunk_left == -1:
                end = self._raw.find(b"\r\n")
                if end < 0:
                    return False
                size = bytes(self._raw[:end]).split(b";", 1)[0].strip()
                try:
                    self._chunk_left = int(size, 16)
                except ValueError:
                    raise OSError("aprsd sent a malformed chunk") from None
                del self._raw[: end + 2]
                if self._chunk_left == 0:
                    self._eof = True
                    return True
            if self._chunk_left > 0:
                if not self._raw:
                    return False
                take = bytes(self._raw[: self._chunk_left])
                del self._raw[: len(take)]
                self._data += take
                self._chunk_left -= len(take)
                if self._chunk_left > 0:
                    return False
            if self._chunk_left == 0:  # the CRLF that closes a chunk
                if len(self._raw) < 2:
                    return False
                del self._raw[:2]
                self._chunk_left = -1
                if self._data:
                    return True

    def readline(self) -> bytes:
        while True:
            nl = self._data.find(b"\n")
            if nl >= 0:
                line = bytes(self._data[: nl + 1])
                del self._data[: nl + 1]
                return line
            if self._eof:
                line, self._data = bytes(self._data), bytearray()
                return line
            if self._chunked:
                had = len(self._data)
                if self._raw and (self._decode() or len(self._data) != had):
                    continue  # progress: look for a line again before touching the socket
                if self._eof:
                    continue
            elif self._raw:
                self._data += self._raw
                self._raw.clear()
                continue
            chunk = self._recv()
            if not chunk:
                self._eof = True
                continue
            self._raw += chunk

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


@dataclass(frozen=True)
class SendResult:
    ok: bool
    text: str  # one line for the user


def _error_text(e: urllib.error.HTTPError) -> str:
    """Turn an aprsd error response into one honest line."""
    code, msg = "", ""
    try:
        err = json.load(e).get("error", {})
        code, msg = str(err.get("code", "")), str(err.get("message", ""))
    except ValueError, AttributeError, OSError:
        pass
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
        with urllib.request.urlopen(req, timeout=timeout):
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
    messages (marked stale, with its age), and retries back off up to _MAX_BACKOFF.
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
        self._failures = 0
        self._last_ok: float | None = None  # monotonic time of the last good snapshot
        self._msgs: dict[str, dict] = {}  # message id -> message, the snapshot plus events
        self._last_id = 0  # highest event id seen or implied by a snapshot rev
        self._retry_hint = 0.0  # reconnect delay suggested by the server's `retry:` field
        self._stream: StreamReader | None = None  # the open event stream, if any
        self._stream_lock = threading.Lock()

    def next_delay(self) -> float:
        """Seconds to wait before the next poll: the interval, doubled per failure, capped."""
        if self._failures == 0:
            return self._interval
        delay = min(self._interval * 2**self._failures, max(_MAX_BACKOFF, self._interval))
        return max(delay, min(self._retry_hint, _MAX_BACKOFF))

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
        except (OSError, ValueError, TypeError) as e:  # PermissionError is an OSError
            self._fail(str(e))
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
        """Show the newest messages, oldest first, in the Messages panel."""
        rows = sorted(self._msgs.values(), key=lambda m: (str(m.get("created", "")), str(m["id"])))
        self._buffer.replace_from_aprsd(rows[-_LIMIT:])

    def _can_stream(self) -> bool:
        return self.info is not None and _EVENTS in self.info.capabilities

    def _open_stream(self) -> StreamReader:
        parsed = urllib.parse.urlsplit(self._url)
        host, port = parsed.hostname, parsed.port
        path = f"{parsed.path.rstrip('/')}/v1/events"
        # Values that end up in a request header: refuse anything that could add a header.
        for value in (self._token, path, host or ""):
            if "\r" in value or "\n" in value:
                raise ValueError("aprsd url or token contains a line break")
        secure = parsed.scheme == "https"
        sock = socket.create_connection((host, port or (443 if secure else 80)), timeout=5.0)
        if secure:
            import ssl

            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        reader = StreamReader(sock, self._stop, idle_limit=_STREAM_TIMEOUT)
        with self._stream_lock:
            self._stream = reader
        authority = f"{host}:{port}" if port else str(host)
        request = (
            f"GET {path} HTTP/1.1\r\nHost: {authority}\r\n"
            f"Authorization: Bearer {self._token}\r\nAccept: text/event-stream\r\n"
            f"Cache-Control: no-cache\r\nLast-Event-ID: {self._last_id}\r\n"
            "Connection: close\r\n\r\n"
        )
        sock.sendall(request.encode("ascii"))
        reader.read_head()
        if reader.status in (401, 403):
            raise PermissionError("aprsd rejected the token (check [aprsd] token)")
        if reader.status != 200:
            raise OSError(f"aprsd events HTTP {reader.status}")
        if "text/event-stream" not in reader.headers.get("content-type", ""):
            raise OSError("aprsd /v1/events is not an event stream")
        return reader

    def _close_stream(self) -> None:
        with self._stream_lock:
            reader, self._stream = self._stream, None
        if reader is not None:
            reader.close()

    def _follow_events(self) -> None:
        """Read events until the stream ends or fails. Never raises."""
        try:
            resp = self._open_stream()
            self._failures = 0  # the stream is up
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
        except (OSError, ValueError, TypeError, http.client.HTTPException) as e:
            self._fail(str(e) or type(e).__name__)
        except Exception as e:  # a follower that dies silently is worse than a noisy one
            logger.exception("aprsd event stream crashed")
            self._fail(f"aprsd client error ({type(e).__name__})")
        finally:
            self._close_stream()

    def _on_event(self, ev: SseEvent) -> None:
        if ev.event == "resync":
            # The server could not replay everything after our id (history too short, restart,
            # or our id is from the future): list again, then go on from the id it names.
            msgs = fetch_messages(self._url, self._token)
            self._apply_snapshot(msgs, int(ev.id) if ev.id.isdigit() else None)
            return
        if ev.id.isdigit():
            self._last_id = max(self._last_id, int(ev.id))
        if ev.event not in ("message.created", "message.updated"):
            return  # route.changed and anything newer: additive, not ours yet
        try:
            msg = json.loads(ev.data)
        except ValueError:
            logger.debug("aprsd: skipping an event with malformed data")
            return
        if not isinstance(msg, dict) or msg.get("id") is None:
            return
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
        event stream is shut down at once."""
        self._stop.set()
        self._close_stream()
        if wait > 0 and self._thread is not None:
            self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()  # info + snapshot; also the whole job when events are not offered
            if self._can_stream() and self._failures == 0 and not self._stop.is_set():
                self._follow_events()  # blocks until the stream ends or fails
            self._stop.wait(self.next_delay())
