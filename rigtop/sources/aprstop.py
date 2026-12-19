"""Read-only client for the aprstop local API: polls the message list into a MessageBuffer."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from loguru import logger

from rigtop.sinks.tui import MessageBuffer

_LIMIT = 50


def fetch_messages(url: str, token: str, timeout: float = 5.0) -> list[dict]:
    """GET /v1/messages, oldest first. Raises OSError, ValueError or TypeError on failure."""
    req = urllib.request.Request(
        f"{url.rstrip('/')}/v1/messages?limit={_LIMIT}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise PermissionError("aprstop rejected the token (check [aprstop] token)") from e
        raise OSError(f"aprstop HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise OSError(f"aprstop unreachable: {e.reason}") from e
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        raise TypeError("unexpected aprstop response")
    return [m for m in reversed(msgs) if isinstance(m, dict)]  # API is newest first


@dataclass(frozen=True)
class SendResult:
    ok: bool
    text: str  # one line for the user


def _error_text(e: urllib.error.HTTPError) -> str:
    """Turn an aprstop error response into one honest line."""
    code, msg = "", ""
    try:
        err = json.load(e).get("error", {})
        code, msg = str(err.get("code", "")), str(err.get("message", ""))
    except ValueError, AttributeError, OSError:
        pass
    detail = (f"{code}: {msg}" if code and msg else code or msg or f"HTTP {e.code}")[:200]
    if e.code in (401, 403):
        return "Not sent: aprstop rejected the token (check [aprstop] token)"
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
        return SendResult(False, f"Not sent: aprstop unreachable ({e.reason})")
    except TimeoutError:
        return SendResult(False, "aprstop did not answer in time: the message may have been sent")
    except OSError as e:
        return SendResult(False, f"aprstop connection lost: the message may have been sent ({e})")
    return SendResult(True, f"→ {dest}: {text}")


class AprstopInbox:
    """Background poller that keeps *buffer* in step with aprstop's message list."""

    def __init__(self, url: str, token: str, buffer: MessageBuffer, interval: float = 3.0) -> None:
        self._url = url
        self._token = token
        self._buffer = buffer
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll_once(self) -> None:
        try:
            msgs = fetch_messages(self._url, self._token)
        except (OSError, ValueError, TypeError) as e:  # PermissionError is an OSError
            logger.debug("aprstop poll failed: {}", e)
            self._buffer.set_status(str(e))
            return
        self._buffer.replace_from_aprstop(msgs)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="aprstop-inbox", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._interval)
