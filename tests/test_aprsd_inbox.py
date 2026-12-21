"""aprsd inbox: client against a loopback fake server, buffer rendering, config."""

from __future__ import annotations

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

import rigtop.sources.aprsd as aprsd_module
from rigtop.config import AprsdConfig, load_config
from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd import (
    AprsdInbox,
    SendResult,
    fetch_info,
    fetch_messages,
)
from rigtop.sources.aprsd_view import show_messages

TOKEN = "s3cret"


def _msg(i: str, direction: str, state: str, peer="W1AW", text="hi", msgno="", **kw) -> dict:
    return {
        "id": i,
        "direction": direction,
        "state": state,
        "peer": peer,
        "text": text,
        "msgno": msgno,
        "created": "2026-12-19T18:40:00Z",
        **kw,
    }


class _Server:
    def __init__(self) -> None:
        self.messages: list[dict] = []  # newest first, like the real API
        self.info: dict = {
            "api_version": "1",
            "app_version": "0.1.0",
            "capabilities": ["messages", "routes"],  # no events: these tests cover polling
        }
        self.status = 200
        self.body: object | None = None
        self.seen: list[tuple[str, str | None]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append((self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._send(401, {"error": {"code": "unauthorized", "message": "no"}})
                    return
                if outer.body is not None:
                    payload = outer.body
                elif self.path == "/v1":
                    payload = outer.info
                else:
                    payload = {"messages": outer.messages}
                self._send(outer.status, payload)

            def _send(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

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


def _lines(buf: MessageBuffer) -> list[str]:
    return [line for _d, _c, line in buf._msgs]


class TestFetch:
    def test_sends_bearer_token_and_returns_oldest_first(self, server):
        server.messages = [_msg("2", "in", "received"), _msg("1", "out", "sent")]
        got = fetch_messages(server.url, TOKEN)
        assert [m["id"] for m in got] == ["1", "2"]
        path, auth = server.seen[0]
        assert path.startswith("/v1/messages")
        assert auth == f"Bearer {TOKEN}"

    def test_wrong_token_is_a_clear_permission_error(self, server):
        with pytest.raises(PermissionError, match="token"):
            fetch_messages(server.url, "nope")

    def test_server_error(self, server):
        server.status = 500
        with pytest.raises(OSError, match="HTTP 500"):
            fetch_messages(server.url, TOKEN)

    def test_unreachable(self, server):
        url = server.url
        server.close()
        with pytest.raises(OSError, match="unreachable"):
            fetch_messages(url, TOKEN, timeout=1)

    def test_unexpected_shape(self, server):
        server.body = {"nope": 1}
        with pytest.raises(TypeError):
            fetch_messages(server.url, TOKEN)


class TestBuffer:
    def test_formats_state_truthfully(self):
        b = MessageBuffer()
        show_messages(
            b,
            [
                _msg("1", "out", "sent", msgno="7"),
                _msg("2", "out", "acked", msgno="8"),
                _msg("3", "out", "expired", msgno="9"),
                _msg("4", "out", "rejected", msgno="10"),
                _msg("5", "out", "failed"),
                _msg("6", "in", "received", peer="SM0ABC", text="yo"),
            ],
        )
        lines = _lines(b)
        assert "✓" not in lines[0] and "✗" not in lines[0]  # sent is not delivered
        assert lines[1].endswith("{8} ✓")
        assert lines[2].endswith("{9} ✗ no ack")
        assert lines[3].endswith("{10} ✗ rejected")
        assert lines[4].endswith("✗ failed")
        assert lines[5].endswith("SM0ABC> yo")

    @pytest.mark.parametrize("direction", ["in", "out"])
    def test_service_text_cannot_drive_the_terminal_or_split_the_row(self, direction):
        b = MessageBuffer()
        hostile = _msg(
            "1",
            direction,
            "sent",
            peer="W1AW\x1b[2J",
            text="hi\x1b]0;pwn\x07\nsecond\rline\ttab\x00\x7f!",
        )
        show_messages(b, [hostile])
        (line,) = _lines(b)
        assert not any(c in line for c in "\x1b\x07\n\r\t\x00\x7f")
        text = "hi0;pwn second line tab!"  # escapes and controls gone, breaks and tabs now spaces
        assert (f"W1AW> {text}" if direction == "in" else f">W1AW: {text}") in line

    def test_a_hostile_message_number_cannot_drive_the_terminal(self):
        b = MessageBuffer()
        show_messages(b, [_msg("1", "out", "acked", msgno="7\x1b[2J\n8")])
        (line,) = _lines(b)
        assert line.endswith("{7 8} ✓")

    def test_bad_timestamp_does_not_crash(self):
        b = MessageBuffer()
        show_messages(b, [_msg("1", "in", "received", created="garbage")])
        assert "--:--:--" in _lines(b)[0]

    def test_unread_counts_only_new_inbound_after_first_load(self):
        b = MessageBuffer()
        first = [_msg("1", "in", "received")]
        show_messages(b, first)
        assert b.unread == 0  # history on startup is not "unread"
        show_messages(b, first)
        assert b.unread == 0
        show_messages(b, [*first, _msg("2", "out", "sent"), _msg("3", "in", "received")])
        assert b.unread == 1  # only the new inbound one
        b.render()
        assert b.unread == 0

    def test_replace_does_not_duplicate(self):
        b = MessageBuffer()
        m = [_msg("1", "in", "received")]
        show_messages(b, m)
        show_messages(b, m)
        assert len(b._msgs) == 1

    def test_status_shown_with_and_without_messages(self):
        b = MessageBuffer()
        b.set_status("aprsd unreachable")
        assert "aprsd unreachable" in b.render().plain
        show_messages(b, [_msg("1", "in", "received")])
        assert "aprsd unreachable" not in b.render().plain
        b.set_status("down")
        out = b.render().plain
        assert "W1AW> hi" in out and "down" in out


class TestInbox:
    def test_poll_fills_buffer(self, server):
        server.messages = [_msg("1", "in", "received", text="hello")]
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()
        assert "hello" in _lines(b)[0]

    def test_failed_poll_keeps_old_messages_and_sets_status(self, server):
        server.messages = [_msg("1", "in", "received", text="hello")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, "wrong", b)
        inbox._token = TOKEN
        inbox.poll_once()
        inbox._token = "wrong"
        inbox.poll_once()
        assert "hello" in _lines(b)[0]
        assert "token" in b._status

    def test_garbage_response_does_not_kill_the_poller(self, server):
        server.body = ["not", "a", "dict"]
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()  # must not raise
        assert b._status

    def test_start_polls_in_background_and_stops(self, server):
        server.messages = [_msg("1", "in", "received", text="bg")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b, interval=0.05)
        inbox.start()
        try:
            for _ in range(100):
                if b._msgs:
                    break
                threading.Event().wait(0.05)
            assert "bg" in _lines(b)[0]
        finally:
            inbox.stop()
        assert inbox._thread is not None
        inbox._thread.join(2)
        assert not inbox._thread.is_alive()


class TestConfig:
    def test_enabled_requires_token(self):
        with pytest.raises(ValidationError, match="token"):
            AprsdConfig(enabled=True)

    def test_url_scheme_is_allowlisted(self):
        with pytest.raises(ValidationError, match="url"):
            AprsdConfig(url="file:///etc/passwd")

    def test_defaults_are_off(self):
        assert AprsdConfig().enabled is False

    def test_loaded_from_toml(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text('[aprsd]\nenabled = true\ntoken = "abc"\npoll_interval = 5\n')
        cfg = load_config(f)
        assert cfg.aprsd is not None
        assert (cfg.aprsd.token, cfg.aprsd.poll_interval) == ("abc", 5)

    def test_absent_section_is_none(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text("")
        assert load_config(f).aprsd is None

    def test_old_aprstop_section_is_an_error_not_ignored(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text('[aprstop]\nenabled = true\ntoken = "abc"\n')
        with pytest.raises(ValueError, match=r"renamed to \[aprsd\]"):
            load_config(f)


def _paths(server: _Server) -> list[str]:
    return [p.split("?")[0] for p, _a in server.seen]


class TestCapabilities:
    def test_fetch_info_reads_version_and_capabilities(self, server):
        info = fetch_info(server.url, TOKEN)
        assert info.api_version == "1"
        assert info.app_version == "0.1.0"
        assert info.capabilities == {"messages", "routes"}

    def test_info_is_read_before_messages(self, server):
        AprsdInbox(server.url, TOKEN, MessageBuffer()).poll_once()
        assert _paths(server) == ["/v1", "/v1/messages"]

    def test_info_is_not_reread_while_healthy(self, server):
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer())
        inbox.poll_once()
        inbox.poll_once()
        assert _paths(server) == ["/v1", "/v1/messages", "/v1/messages"]

    def test_other_major_version_is_refused_before_any_message_call(self, server):
        server.info["api_version"] = "2"
        server.messages = [_msg("1", "in", "received", text="must not show")]
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()
        assert "v2" in b._status and "needs v1" in b._status
        assert "/v1/messages" not in _paths(server)
        assert not b._msgs

    def test_missing_messages_capability_is_refused(self, server):
        server.info["capabilities"] = ["routes"]
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()
        assert "messages" in b._status
        assert "/v1/messages" not in _paths(server)

    def test_unknown_extra_capabilities_and_fields_are_ignored(self, server):
        server.info["capabilities"] = ["messages", "teleport"]
        server.info["new_field"] = {"x": 1}
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()
        assert b._status == ""

    def test_malformed_info_is_a_status_not_a_crash(self, server):
        server.info.pop("capabilities")
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()
        assert b._status
        with pytest.raises(TypeError):
            fetch_info(server.url, TOKEN)

    def test_incompatible_api_blocks_send_without_calling_it(self, server):
        server.info["api_version"] = "2"
        calls: list[tuple] = []
        inbox = AprsdInbox(
            server.url,
            TOKEN,
            MessageBuffer(),
            send=lambda *a: calls.append(a) or SendResult(True, ""),
        )
        inbox.poll_once()
        res = inbox.send("W1AW", "hi")
        assert not res.ok and "not supported" in res.text
        assert calls == []

    def test_compatible_api_sends_through(self, server):
        calls: list[tuple] = []
        inbox = AprsdInbox(
            server.url,
            TOKEN,
            MessageBuffer(),
            send=lambda *a: calls.append(a) or SendResult(True, "ok"),
        )
        inbox.poll_once()
        assert inbox.send("W1AW", "hi").ok
        assert calls == [(server.url, TOKEN, "W1AW", "hi")]

    def test_recovers_when_the_service_is_replaced_by_a_compatible_one(self, server):
        server.info["api_version"] = "2"
        server.messages = [_msg("1", "in", "received", text="back")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b, send=lambda *a: SendResult(True, "ok"))
        inbox.poll_once()
        assert not inbox.send("W1AW", "x").ok
        server.info["api_version"] = "1"
        inbox.poll_once()
        assert "back" in _lines(b)[0]
        assert inbox.send("W1AW", "x").ok


class TestFailureIsolation:
    def test_backoff_doubles_and_is_capped(self, server):
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer(), interval=3.0)
        assert inbox.next_delay() == 3.0
        seen = []
        for _ in range(8):
            inbox._failures += 1
            seen.append(inbox.next_delay())
        assert seen[:3] == [6.0, 12.0, 24.0]
        assert max(seen) == 60.0

    def test_backoff_never_goes_below_a_long_interval(self, server):
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer(), interval=100.0)
        inbox._failures = 3
        assert inbox.next_delay() == 100.0

    def test_failures_grow_the_delay_and_success_resets_it(self, server):
        server.status = 500
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer(), interval=1.0)
        inbox.poll_once()
        inbox.poll_once()
        assert inbox.next_delay() == 4.0
        server.status = 200
        inbox.poll_once()
        assert inbox.next_delay() == 1.0

    def test_unauthorized_also_backs_off(self, server):
        inbox = AprsdInbox(server.url, "wrong", MessageBuffer(), interval=1.0)
        inbox.poll_once()
        assert inbox.next_delay() == 2.0

    def test_stale_marker_has_an_age_when_old_messages_are_shown(self):
        b = MessageBuffer()
        show_messages(b, [_msg("1", "in", "received", text="old")])
        b.set_status("aprsd unreachable", last_ok=time.monotonic() - 125)
        out = b.render().plain
        assert "old" in out
        assert "stale" in out and "2m" in out

    def test_no_stale_age_without_messages_or_without_a_good_snapshot(self):
        b = MessageBuffer()
        b.set_status("aprsd unreachable", last_ok=time.monotonic() - 125)
        assert "stale" not in b.render().plain  # nothing old to be stale about
        show_messages(b, [_msg("1", "in", "received")])
        b.set_status("aprsd unreachable")
        assert "stale" not in b.render().plain

    def test_poll_failure_after_success_marks_the_data_stale(self, server):
        server.messages = [_msg("1", "in", "received", text="kept")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b)
        inbox.poll_once()
        server.status = 500
        inbox.poll_once()
        out = b.render().plain
        assert "kept" in out and "HTTP 500" in out and "stale" in out

    def test_recovery_clears_the_stale_marker(self, server):
        server.messages = [_msg("1", "in", "received", text="kept")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b)
        inbox.poll_once()
        server.status = 500
        inbox.poll_once()
        server.status = 200
        inbox.poll_once()
        assert "stale" not in b.render().plain
        assert b._status == ""

    def test_broken_http_reply_is_a_status_not_a_dead_poller(self, server, monkeypatch):
        def boom(*a, **k):
            raise http.client.BadStatusLine("garbage")

        monkeypatch.setattr(aprsd_module, "_urlopen", boom)
        b = MessageBuffer()
        AprsdInbox(server.url, TOKEN, b).poll_once()  # must not raise
        assert "broken reply" in b._status

    def test_unexpected_exception_is_contained(self, server, monkeypatch):
        import rigtop.sources.aprsd as mod

        def boom(*a, **k):
            raise RuntimeError("bug")

        monkeypatch.setattr(mod, "fetch_messages", boom)
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b)
        inbox.poll_once()  # must not raise
        assert "client error" in b._status
        assert inbox.next_delay() > 3.0

    def test_disabled_means_no_thread_and_no_request(self, server):
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer())
        assert inbox._thread is None
        assert server.seen == []

    def test_result_arriving_after_stop_is_not_written(self, server, monkeypatch):
        import rigtop.sources.aprsd as mod

        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b)

        def late(*a, **k):
            inbox.stop()  # shutdown happens while the request is in flight
            return [_msg("1", "in", "received", text="late")]

        monkeypatch.setattr(mod, "fetch_messages", late)
        inbox.poll_once()
        assert not b._msgs

    def test_service_replaced_during_an_outage_is_rechecked(self, server):
        # A healthy poll cached GET /v1; after a failure it must be read again, because the
        # service behind the same port may now speak another API version.
        server.messages = [_msg("1", "in", "received", text="old")]
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, TOKEN, b, send=lambda *a: SendResult(True, "ok"))
        inbox.poll_once()
        server.status = 500
        inbox.poll_once()
        server.status = 200
        server.info["api_version"] = "2"
        inbox.poll_once()
        assert "v2" in b._status
        assert not inbox.send("W1AW", "x").ok

    def test_stop_ends_the_worker_even_in_a_long_backoff_wait(self, server):
        server.status = 500
        inbox = AprsdInbox(server.url, TOKEN, MessageBuffer(), interval=30.0)
        inbox.start()
        for _ in range(100):
            if inbox._failures:
                break
            time.sleep(0.05)
        assert inbox._failures >= 1  # now sleeping 60 s between attempts
        inbox.stop(wait=2)
        assert inbox._thread is not None and not inbox._thread.is_alive()
