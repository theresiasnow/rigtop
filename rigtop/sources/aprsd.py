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

_LIMIT = 50
_API_MAJOR = "1"  # the only API version this client speaks
_NEEDED = "messages"  # capability the inbox cannot work without
_MAX_BACKOFF = 60.0  # seconds; the retry delay never grows past this
_INFO_TIMEOUT = 3.0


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

    def next_delay(self) -> float:
        """Seconds to wait before the next poll: the interval, doubled per failure, capped."""
        if self._failures == 0:
            return self._interval
        return min(self._interval * 2**self._failures, max(_MAX_BACKOFF, self._interval))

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
        self._buffer.replace_from_aprsd(msgs)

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
        """Ask the worker to stop. A request in flight ends within its own timeout."""
        self._stop.set()
        if wait > 0 and self._thread is not None:
            self._thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.next_delay())
