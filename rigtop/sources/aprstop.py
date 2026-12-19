"""Read-only client for the aprstop local API: polls the message list into a MessageBuffer."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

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
