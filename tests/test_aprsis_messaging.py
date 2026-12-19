"""APRS-IS messaging: send path, acks, retries, give-up — fake socket, no network."""

from __future__ import annotations

import threading
from types import SimpleNamespace

from rigtop.sinks.aprsis import AprsIsSink
from rigtop.sinks.tui import MessageBuffer, RigtopApp


class FakeSock:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[bytes] = []
        self.fail = fail

    def sendall(self, data: bytes) -> None:
        if self.fail:
            raise OSError("broken pipe")
        self.sent.append(data)


def _sink(sock: FakeSock | None = None, connected: bool = True) -> AprsIsSink:
    s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
    s._sock = sock
    s._connected = connected and sock is not None
    s.msg_buffer = MessageBuffer()
    return s


def _lines(s: AprsIsSink) -> list[str]:
    return [line for _d, _c, line in s.msg_buffer._msgs]


class TestSend:
    def test_not_connected_returns_none_and_records_nothing(self):
        s = _sink(None)
        assert s.send_message("W1AW", "hi") is None
        assert _lines(s) == []
        assert s._pending_acks == {}

    def test_sent_once_with_msgno_in_packet_and_buffer(self):
        sock = FakeSock()
        s = _sink(sock)
        msgno = s.send_message("w1aw", "hi")
        assert msgno is not None
        assert sock.sent == [f"N0CALL-9>APRS,TCPIP*::W1AW     :hi{{{msgno}\r\n".encode()]
        assert len(_lines(s)) == 1
        assert f"{{{msgno}}}" in _lines(s)[0]
        assert msgno in s._pending_acks

    def test_send_failure_returns_none_and_marks_failed(self):
        s = _sink(FakeSock(fail=True))
        assert s.send_message("W1AW", "hi") is None
        assert s._pending_acks == {}
        assert "✗ send failed" in _lines(s)[0]

    def test_non_ascii_text_is_a_failed_send_not_a_crash(self):
        s = _sink(FakeSock())
        assert s.send_message("W1AW", "hej å") is None
        assert s._pending_acks == {}

    def test_msgno_does_not_restart_at_one(self):
        # Fixed start 1 meant every run reused msgnos; random start makes a clash unlikely.
        starts = {AprsIsSink(callsign="A", server="x", passcode="1")._msg_seq for _ in range(20)}
        assert len(starts) > 1

    def test_msgno_wraps_without_zero_and_skips_pending(self):
        s = _sink(FakeSock())
        s._msg_seq = 99998
        a = s.send_message("W1AW", "a")
        b = s.send_message("W1AW", "b")
        c = s.send_message("W1AW", "c")
        assert (a, b, c) == ("99999", "1", "2")
        s._msg_seq = 0
        assert s.send_message("W1AW", "d") == "3"  # 1 and 2 are still pending, so skipped

    def test_concurrent_sends_get_unique_msgnos(self):
        s = _sink(FakeSock())
        out: list[str | None] = []
        lock = threading.Lock()

        def go() -> None:
            for _ in range(50):
                n = s.send_message("W1AW", "x")
                with lock:
                    out.append(n)

        ts = [threading.Thread(target=go) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert None not in out
        assert len(set(out)) == 400
        assert len(s._pending_acks) == 400


class TestAckRej:
    def _incoming(self, s: AprsIsSink, body: str) -> None:
        s._handle_message(f"W1AW>APRS,TCPIP*::{'N0CALL-9':<9}:{body}")

    def test_ack_clears_pending_and_marks_buffer(self):
        s = _sink(FakeSock())
        msgno = s.send_message("W1AW", "hi")
        self._incoming(s, f"ack{msgno}")
        assert s._pending_acks == {}
        assert _lines(s)[0].endswith("✓")

    def test_rej_clears_pending_and_marks_failed(self):
        s = _sink(FakeSock())
        msgno = s.send_message("W1AW", "hi")
        self._incoming(s, f"rej{msgno}")
        assert s._pending_acks == {}
        assert _lines(s)[0].endswith("✗ rejected")

    def test_stray_rej_changes_nothing(self):
        s = _sink(FakeSock())
        s.send_message("W1AW", "hi")
        before = list(_lines(s))
        self._incoming(s, "rej424242")
        assert _lines(s) == before


class TestRetry:
    def test_resends_when_due_and_decrements(self):
        sock = FakeSock()
        s = _sink(sock)
        msgno = s.send_message("W1AW", "hi")
        dest, text, retries, _t = s._pending_acks[msgno]
        s._pending_acks[msgno] = (dest, text, retries, 0.0)  # due now
        s._retry_pending()
        assert len(sock.sent) == 2
        assert s._pending_acks[msgno][2] == retries - 1

    def test_gives_up_and_tells_the_user(self):
        sock = FakeSock()
        s = _sink(sock)
        msgno = s.send_message("W1AW", "hi")
        s._pending_acks[msgno] = ("W1AW", "hi", 0, 0.0)
        s._retry_pending()
        assert s._pending_acks == {}
        assert _lines(s)[0].endswith("✗ no ack")
        assert len(sock.sent) == 1  # no further resend

    def test_ack_during_retry_send_is_not_resurrected(self):
        class AckingSock(FakeSock):
            def sendall(self, data: bytes) -> None:
                super().sendall(data)
                if len(self.sent) == 2:  # the retry
                    sink._pending_acks.pop(msgno)

        sock = AckingSock()
        sink = _sink(sock)
        msgno = sink.send_message("W1AW", "hi")
        sink._pending_acks[msgno] = ("W1AW", "hi", 3, 0.0)
        sink._retry_pending()
        assert msgno not in sink._pending_acks


class TestMessageBufferFailed:
    def test_failed_marks_matching_tx_only(self):
        b = MessageBuffer()
        b.push_tx("A", "one", "1")
        b.push_tx("B", "two", "2")
        b.mark_failed("1", "no ack")
        lines = [ln for _d, _c, ln in b._msgs]
        assert lines[0].endswith("✗ no ack")
        assert "✗" not in lines[1]

    def test_acked_message_is_not_later_marked_failed(self):
        b = MessageBuffer()
        b.push_tx("A", "one", "1")
        b.mark_ack("1")
        b.mark_failed("1", "no ack")
        assert "✗" not in b._msgs[0][2]


class TestCmdMsg:
    """RigtopApp._cmd_msg: honest notifications, no double push, off the UI thread."""

    def _run(self, sink: AprsIsSink):
        done = threading.Event()
        calls: list[tuple[str, dict]] = []
        caller: list[str] = []

        def call_from_thread(fn, *a, **kw):
            caller.append(threading.current_thread().name)
            fn(*a, **kw)
            done.set()

        def notify(msg, **kw):
            calls.append((msg, kw))

        app = SimpleNamespace(
            _aprstop_send=None,
            _aprs_active=True,
            _sinks=[sink],
            _msg_buffer=sink.msg_buffer,
            notify=notify,
            call_from_thread=call_from_thread,
        )
        RigtopApp._cmd_msg(app, ["w1aw", "hello", "there"])
        assert done.wait(5)
        return calls, caller

    def test_not_connected_says_not_sent(self):
        s = _sink(None)
        calls, _ = self._run(s)
        assert len(calls) == 1
        assert calls[0][0].startswith("Not sent to W1AW")
        assert calls[0][1]["severity"] == "error"
        assert _lines(s) == []

    def test_connected_pushes_once_and_confirms(self):
        sock = FakeSock()
        s = _sink(sock)
        calls, caller = self._run(s)
        assert calls == [("→ W1AW: hello there", {})]
        assert len(_lines(s)) == 1
        assert len(sock.sent) == 1
        assert caller[0] != threading.main_thread().name  # sendall ran off the calling thread
