"""Sending through aprsd: POST /v1/messages against a loopback fake, and :msg routing."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from rigtop.sinks.tui import RigtopApp
from rigtop.sources.aprsd import SendResult, send_message

TOKEN = "s3cret"


class _Server:
    def __init__(self) -> None:
        self.status = 201
        self.body: bytes = b'{"id": "1", "state": "sent"}'
        self.headers: dict[str, str] = {}
        self.delay = 0.0
        self.requests: list[tuple[str, str, str | None, dict]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append(
                    (self.command, self.path, self.headers.get("Authorization"), json.loads(raw))
                )
                if outer.delay:
                    time.sleep(outer.delay)
                try:
                    self.send_response(outer.status)
                    for k, v in outer.headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(outer.body)))
                    self.end_headers()
                    self.wfile.write(outer.body)
                except OSError:
                    pass  # client gave up (timeout test)

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self._srv.server_port}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def server():
    s = _Server()
    yield s
    s.close()


def _err(code: str, message: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": message}}).encode()


class TestSend:
    def test_posts_the_right_request(self, server):
        r = send_message(server.url, TOKEN, "W1AW", "hello")
        assert r == SendResult(True, "→ W1AW: hello")
        method, path, auth, body = server.requests[0]
        assert (method, path, auth) == ("POST", "/v1/messages", f"Bearer {TOKEN}")
        assert body["dest"] == "W1AW"
        assert body["text"] == "hello"
        assert body["route"] == "aprs-is"  # required by the API, no default
        assert 1 <= len(body["client_ref"]) <= 64

    def test_client_ref_differs_per_send(self, server):
        send_message(server.url, TOKEN, "W1AW", "a")
        send_message(server.url, TOKEN, "W1AW", "a")
        assert server.requests[0][3]["client_ref"] != server.requests[1][3]["client_ref"]

    def test_200_existing_message_counts_as_sent(self, server):
        server.status = 200
        assert send_message(server.url, TOKEN, "W1AW", "x").ok

    @pytest.mark.parametrize(
        ("status", "code", "expect"),
        [
            (409, "route_disabled", "route_disabled"),
            (409, "loop_detected", "loop_detected"),
            (422, "invalid_request", "invalid_request"),
            (502, "transmit_failed", "transmit failed"),
        ],
    )
    def test_error_statuses_are_not_sent_and_say_why(self, server, status, code, expect):
        server.status = status
        server.body = _err(code, "details here")
        r = send_message(server.url, TOKEN, "W1AW", "x")
        assert not r.ok
        assert r.text.startswith("Not sent")
        assert expect in r.text
        assert "details here" in r.text

    def test_rate_limit_includes_retry_after(self, server):
        server.status = 429
        server.body = _err("rate_limited", "slow down")
        server.headers = {"Retry-After": "42"}
        r = send_message(server.url, TOKEN, "W1AW", "x")
        assert not r.ok
        assert "rate limited" in r.text and "42" in r.text

    def test_bad_token(self, server):
        server.status = 401
        server.body = _err("unauthorized", "no")
        r = send_message(server.url, "bad", "W1AW", "x")
        assert not r.ok and "token" in r.text

    def test_error_body_that_is_not_json(self, server):
        server.status = 500
        server.body = b"<html>oops</html>"
        r = send_message(server.url, TOKEN, "W1AW", "x")
        assert not r.ok and "HTTP 500" in r.text

    def test_server_message_is_truncated(self, server):
        server.status = 422
        server.body = _err("invalid_request", "A" * 5000)
        assert len(send_message(server.url, TOKEN, "W1AW", "x").text) < 300

    def test_unreachable_is_definitely_not_sent(self, server):
        url = server.url
        server.close()
        r = send_message(url, TOKEN, "W1AW", "x", timeout=2)
        assert not r.ok and r.text.startswith("Not sent") and "unreachable" in r.text

    def test_a_201_with_a_hostile_body_is_still_sent(self, server):
        server.body = b"[" * 100_000  # deep enough to blow the JSON parser's recursion limit
        assert send_message(server.url, TOKEN, "W1AW", "x").ok

    def test_a_201_with_an_oversized_body_is_still_sent(self, server):
        server.body = b" " * (1 << 20)
        assert send_message(server.url, TOKEN, "W1AW", "x").ok

    def test_timeout_does_not_claim_not_sent(self, server):
        server.delay = 1.0
        r = send_message(server.url, TOKEN, "W1AW", "x", timeout=0.2)
        assert not r.ok
        assert "may have been sent" in r.text
        assert not r.text.startswith("Not sent")


class TestCmdMsgRouting:
    def _app(self, send, sinks=()):
        done = threading.Event()
        notes: list[tuple[str, dict]] = []

        def call_from_thread(fn, *a, **kw):
            fn(*a, **kw)
            done.set()

        app = SimpleNamespace(
            _aprsd_send=send,
            _sinks=list(sinks),
            _aprs_active=False,  # `:aprs on` was never run
            _msg_buffer=None,
            notify=lambda msg, **kw: notes.append((msg, kw)),
            call_from_thread=call_from_thread,
        )
        return app, notes, done

    def test_routes_through_aprsd_without_aprs_on(self):
        calls = []

        def send(dest, text):
            calls.append((dest, text))
            return SendResult(True, f"→ {dest}: {text}")

        app, notes, done = self._app(send)
        RigtopApp._cmd_msg(app, ["w1aw", "hello", "there"])
        assert done.wait(5)
        assert calls == [("W1AW", "hello there")]
        assert notes == [("→ W1AW: hello there", {"severity": "information"})]

    def test_send_runs_off_the_calling_thread(self):
        seen = []

        def send(dest, text):
            seen.append(threading.current_thread())
            return SendResult(True, "ok")

        app, _, done = self._app(send)
        RigtopApp._cmd_msg(app, ["W1AW", "x"])
        assert done.wait(5)
        assert seen[0] is not threading.current_thread()  # a slow aprsd can't freeze the UI

    def test_failure_is_shown_as_error(self):
        app, notes, done = self._app(lambda d, t: SendResult(False, "Not sent: rate limited"))
        RigtopApp._cmd_msg(app, ["W1AW", "x"])
        assert done.wait(5)
        assert notes == [("Not sent: rate limited", {"severity": "error"})]

    def test_server_text_cannot_inject_markup(self):
        app, notes, done = self._app(lambda d, t: SendResult(False, "Not sent: [bold red]x[/]"))
        RigtopApp._cmd_msg(app, ["W1AW", "x"])
        assert done.wait(5)
        assert "[bold red]" not in notes[0][0].replace("\\[", "")  # escaped, not interpreted
        assert notes[0][0].startswith("Not sent: \\[bold red]")

    def test_usage_shown_even_with_aprsd(self):
        called = []
        app, notes, _ = self._app(lambda d, t: called.append(1))
        RigtopApp._cmd_msg(app, ["W1AW"])
        assert called == []
        assert notes[0][1]["severity"] == "warning"

    def test_without_aprsd_the_old_path_still_needs_aprs_on(self):
        app, notes, _ = self._app(None)
        RigtopApp._cmd_msg(app, ["W1AW", "hi"])
        assert "APRS not active" in notes[0][0]
