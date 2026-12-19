"""aprsd inbox: client against a loopback fake server, buffer rendering, config."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import ValidationError

from rigtop.config import AprsdConfig, load_config
from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd import AprsdInbox, fetch_messages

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
                payload = outer.body if outer.body is not None else {"messages": outer.messages}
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
        b.replace_from_aprsd(
            [
                _msg("1", "out", "sent", msgno="7"),
                _msg("2", "out", "acked", msgno="8"),
                _msg("3", "out", "expired", msgno="9"),
                _msg("4", "out", "rejected", msgno="10"),
                _msg("5", "out", "failed"),
                _msg("6", "in", "received", peer="SM0ABC", text="yo"),
            ]
        )
        lines = _lines(b)
        assert "✓" not in lines[0] and "✗" not in lines[0]  # sent is not delivered
        assert lines[1].endswith("{8} ✓")
        assert lines[2].endswith("{9} ✗ no ack")
        assert lines[3].endswith("{10} ✗ rejected")
        assert lines[4].endswith("✗ failed")
        assert lines[5].endswith("SM0ABC> yo")

    def test_bad_timestamp_does_not_crash(self):
        b = MessageBuffer()
        b.replace_from_aprsd([_msg("1", "in", "received", created="garbage")])
        assert "--:--:--" in _lines(b)[0]

    def test_unread_counts_only_new_inbound_after_first_load(self):
        b = MessageBuffer()
        first = [_msg("1", "in", "received")]
        b.replace_from_aprsd(first)
        assert b.unread == 0  # history on startup is not "unread"
        b.replace_from_aprsd(first)
        assert b.unread == 0
        b.replace_from_aprsd([*first, _msg("2", "out", "sent"), _msg("3", "in", "received")])
        assert b.unread == 1  # only the new inbound one
        b.render()
        assert b.unread == 0

    def test_replace_does_not_duplicate(self):
        b = MessageBuffer()
        m = [_msg("1", "in", "received")]
        b.replace_from_aprsd(m)
        b.replace_from_aprsd(m)
        assert len(b._msgs) == 1

    def test_status_shown_with_and_without_messages(self):
        b = MessageBuffer()
        b.set_status("aprsd unreachable")
        assert "aprsd unreachable" in b.render().plain
        b.replace_from_aprsd([_msg("1", "in", "received")])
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
