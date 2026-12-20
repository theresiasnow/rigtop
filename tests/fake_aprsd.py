"""A loopback stand-in for aprsd's local API (no real aprsd, no RF) with controllable /v1/events.

It mirrors what the real server (aprsd/api.py, stdlib http.server) does where that matters:
HTTP/1.0 status line, a close-delimited event stream, and optionally the ``retry:`` and
``: connected`` preamble written right after the headers.
"""

from __future__ import annotations

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "s3cret"
END = object()  # tells a stream handler to close its connection


def msg(i: str, *, state="sent", rev=0, created="2026-12-19T18:40:00Z", **kw) -> dict:
    return {
        "id": i,
        "direction": kw.pop("direction", "in"),
        "state": state,
        "peer": kw.pop("peer", "W1AW"),
        "text": kw.pop("text", f"text-{i}"),
        "msgno": "",
        "created": created,
        "rev": rev,
        **kw,
    }


def ev(eid: int | None, name: str, data) -> str:
    payload = data if isinstance(data, str) else json.dumps(data)
    head = f"id: {eid}\n" if eid is not None else ""
    return f"{head}event: {name}\ndata: {payload}\n\n"


class FakeAprsd:
    def __init__(self) -> None:
        self.messages: list[dict] = []  # newest first, like the real API
        self.capabilities = ["messages", "routes", "events"]
        self.messages_status = 200
        self.messages_redirect: str | None = None  # answer /v1/messages with a 302 to this url
        self.events_status = 200
        self.events_type = "text/event-stream"
        self.events_chunked = False
        self.events_garbage: bytes | None = None  # reply with these raw bytes instead
        self.preamble = False  # write the real server's `retry: 3000` + `: connected` first
        self.split_writes = False  # deliver each frame in two TCP writes
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.request_times: list[tuple[str, float]] = []
        self.streams: queue.Queue = queue.Queue()  # one outbox per accepted stream
        self.outboxes: list[queue.Queue] = []
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"  # the stdlib default, which the real server uses

            def do_GET(self):
                path = self.path.split("?")[0]
                with outer.lock:
                    outer.requests.append((path, dict(self.headers)))
                    outer.request_times.append((path, time.monotonic()))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._json(401, {"error": {"code": "unauthorized", "message": "no"}})
                if path == "/v1":
                    caps = outer.capabilities
                    return self._json(
                        200, {"api_version": "1", "app_version": "t", "capabilities": caps}
                    )
                if path == "/v1/messages":
                    if outer.messages_redirect:
                        self.send_response(302)
                        self.send_header("Location", outer.messages_redirect)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if outer.messages_status != 200:
                        return self._json(outer.messages_status, {"error": {"code": "x"}})
                    return self._json(200, {"messages": outer.messages})
                if path == "/v1/events":
                    return self._events()
                return self._json(404, {})

            def _json(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _write(self, text: str) -> None:
                data = text.encode()
                parts = [data[: len(data) // 2], data[len(data) // 2 :]]
                for part in parts if outer.split_writes else [data]:
                    if outer.events_chunked:
                        part = f"{len(part):x}\r\n".encode() + part + b"\r\n"
                    self.wfile.write(part)
                    self.wfile.flush()
                    if outer.split_writes:
                        time.sleep(0.05)

            def _events(self):
                if outer.events_garbage is not None:
                    self.wfile.write(outer.events_garbage)
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if outer.events_status != 200:
                    return self._json(outer.events_status, {"error": {"code": "x", "message": "y"}})
                self.send_response(200)
                self.send_header("Content-Type", outer.events_type)
                self.send_header("Cache-Control", "no-cache")
                if outer.events_chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                box: queue.Queue = queue.Queue()
                with outer.lock:
                    outer.outboxes.append(box)
                try:
                    if outer.preamble:
                        self._write("retry: 3000\n: connected\n\n")
                    outer.streams.put(box)
                    while True:
                        item = box.get()
                        if item is END:
                            if outer.events_chunked:
                                self.wfile.write(b"0\r\n\r\n")
                            self.close_connection = True
                            return
                        self._write(item)
                except OSError:
                    self.close_connection = True

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._srv.server_port}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def next_stream(self, timeout=5.0) -> queue.Queue:
        return self.streams.get(timeout=timeout)

    def paths(self) -> list[str]:
        with self.lock:
            return [p for p, _ in self.requests]

    def event_requests(self) -> list[dict[str, str]]:
        with self.lock:
            return [h for p, h in self.requests if p == "/v1/events"]

    def event_request_times(self) -> list[float]:
        with self.lock:
            return [t for p, t in self.request_times if p == "/v1/events"]

    def close(self) -> None:
        with self.lock:
            boxes = list(self.outboxes)
        for box in boxes:  # let every stream handler thread end
            box.put(END)
        self._srv.shutdown()
        self._srv.server_close()
