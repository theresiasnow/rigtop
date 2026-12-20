"""APRS-IS receiver: a server that hangs up must not make the thread spin."""

from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

from loguru import logger

from rigtop.sinks.aprsis import AprsIsSink


class HangUpSock:
    """recv() returns b'' forever, like a socket whose peer has closed."""

    def __init__(self) -> None:
        self.recv_calls = 0
        self.closed = 0

    def recv(self, n: int) -> bytes:
        self.recv_calls += 1
        return b""

    def close(self) -> None:
        self.closed += 1


def _capture_warnings():
    seen: list[str] = []
    hid = logger.add(lambda m: seen.append(m.record["message"]), level="WARNING")
    return seen, hid


def _sink(sock) -> AprsIsSink:
    s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
    s._sock = sock
    s._connected = True
    return s


def _run_receiver(s: AprsIsSink) -> threading.Thread:
    t = threading.Thread(target=s._receiver_loop, daemon=True)
    t.start()
    return t


def _stop(s: AprsIsSink, t: threading.Thread) -> None:
    s._stop_event.set()
    t.join(3)


class TestPeerHangUp:
    def test_empty_reads_end_the_session_instead_of_spinning(self):
        sock = HangUpSock()
        s = _sink(sock)
        t = _run_receiver(s)
        time.sleep(0.3)  # a spinning loop would make tens of thousands of calls by now
        try:
            assert sock.recv_calls == 1
            assert sock.closed == 1
            assert s._sock is None and not s.connected
        finally:
            _stop(s, t)
        assert not t.is_alive()

    def test_a_new_connection_made_meanwhile_is_not_dropped(self):
        old, new = HangUpSock(), HangUpSock()
        s = _sink(new)  # reconnect already replaced the socket the receiver is holding
        seen, hid = _capture_warnings()
        try:
            s._peer_closed(old, "test")
        finally:
            logger.remove(hid)
        assert s._sock is new and s.connected
        assert old.closed == 0 and new.closed == 0  # not ours to close: its replacer did
        assert not seen  # the live session is fine: nothing to warn about

    def test_a_partial_line_is_not_glued_onto_the_next_session(self):
        # Half a packet arrives, the server hangs up, a reconnect hands the receiver a new
        # socket: the fragment must be discarded, not prepended to the new session's data.
        class Next(HangUpSock):
            def __init__(self):
                super().__init__()
                self.sent = False

            def recv(self, n):
                if not self.sent:
                    self.sent = True
                    return b"W1AW>APRS:>fresh\r\n"
                raise TimeoutError

        nxt = Next()

        class Partial(HangUpSock):
            def recv(self, n):
                self.recv_calls += 1
                if self.recv_calls == 1:
                    return b"N0CALL>APRS:!5919.80N/0180"
                sink._sock = nxt  # the keepalive loop reconnected meanwhile
                return b""

        pushed: list[str] = []
        sink = _sink(Partial())
        sink.aprs_buffer = type("B", (), {"push": staticmethod(pushed.append)})()
        t = _run_receiver(sink)
        deadline = time.monotonic() + 2
        while not pushed and time.monotonic() < deadline:
            time.sleep(0.02)
        _stop(sink, t)
        assert pushed == ["W1AW>APRS:>fresh"]

    def test_real_loopback_server_that_closes_after_login(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=30)
        peer, _ = server.accept()
        s = _sink(client)
        t = _run_receiver(s)
        try:
            time.sleep(0.1)
            peer.close()  # the server hangs up
            deadline = time.monotonic() + 2
            while s._sock is not None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert s._sock is None and not s.connected
            # _peer_closed forgets the socket first and closes it right after (with a log line in
            # between), so wait for the close itself instead of assuming it already happened.
            while client.fileno() != -1 and time.monotonic() < deadline:
                time.sleep(0.02)
            assert client.fileno() == -1
        finally:
            _stop(s, t)
            server.close()
        assert not t.is_alive()

    def test_data_still_flows_before_the_hang_up(self):
        class Talks(HangUpSock):
            def recv(self, n):
                self.recv_calls += 1
                return b"W1AW>APRS:>hello\r\n" if self.recv_calls == 1 else b""

        pushed: list[str] = []
        s = _sink(Talks())
        s.aprs_buffer = type("B", (), {"push": staticmethod(pushed.append)})()
        t = _run_receiver(s)
        time.sleep(0.2)
        _stop(s, t)
        assert pushed == ["W1AW>APRS:>hello"]
        assert s._rx_count == 1


class TestSessionEnds:
    def test_a_reset_connection_ends_the_session(self):
        class Reset(HangUpSock):
            def recv(self, n):
                self.recv_calls += 1
                raise ConnectionResetError(10054, "reset by peer")

        sock = Reset()
        s = _sink(sock)
        t = _run_receiver(s)
        time.sleep(0.3)
        try:
            assert sock.recv_calls == 1  # not retried on the dead socket every 5 s
            assert s._sock is None and not s.connected
            assert sock.closed == 1
        finally:
            _stop(s, t)

    def test_our_own_close_is_not_reported_as_a_lost_connection(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=30)
        peer, _ = server.accept()
        seen, hid = _capture_warnings()
        try:
            s = _sink(client)
            s._receiver_thread = _run_receiver(s)
            time.sleep(0.2)
            s.close()
            assert not s._receiver_thread.is_alive()
        finally:
            logger.remove(hid)
            peer.close()
            server.close()
        assert not [m for m in seen if "connection lost" in m]

    def test_close_that_ends_in_an_empty_read_is_not_reported_either(self):
        # Linux-style wake-up: shutdown() makes the blocked recv() return b"", not raise.
        class WakeSock:
            def __init__(self):
                self.woken = threading.Event()

            def recv(self, n):
                self.woken.wait(5)
                return b""

            def shutdown(self, how):
                self.woken.set()

            def close(self):
                pass

        seen, hid = _capture_warnings()
        try:
            s = _sink(WakeSock())
            s._receiver_thread = _run_receiver(s)
            time.sleep(0.1)
            s.close()
            assert not s._receiver_thread.is_alive()
        finally:
            logger.remove(hid)
        assert not [m for m in seen if "connection lost" in m]

    def test_a_real_hang_up_is_reported_once(self):
        seen, hid = _capture_warnings()
        try:
            s = _sink(HangUpSock())
            t = _run_receiver(s)
            time.sleep(0.3)
            _stop(s, t)
        finally:
            logger.remove(hid)
        assert [m for m in seen if "connection lost" in m] == [
            "APRS-IS connection lost: the server closed the connection"
        ]

    def test_a_fragment_does_not_survive_a_reconnect_by_the_keepalive_path(self):
        # The keepalive loop replaces the socket without the receiver ever seeing b"".
        class Fresh(HangUpSock):
            sent = False

            def recv(self, n):
                if not Fresh.sent:
                    Fresh.sent = True
                    return b"W1AW>APRS:>fresh\r\n"
                raise TimeoutError

        class Fragment(HangUpSock):
            def recv(self, n):
                self.recv_calls += 1
                if self.recv_calls == 1:
                    return b"N0CALL>APRS:!5919.80N/0180"
                time.sleep(0.01)
                raise TimeoutError

        pushed: list[str] = []
        s = _sink(Fragment())
        s.aprs_buffer = SimpleNamespace(push=pushed.append)
        t = _run_receiver(s)
        time.sleep(0.15)
        s._sock = Fresh()  # what the keepalive reconnect does
        deadline = time.monotonic() + 2
        while not pushed and time.monotonic() < deadline:
            time.sleep(0.02)
        _stop(s, t)
        assert pushed == ["W1AW>APRS:>fresh"]


class _Conn:
    """A scripted APRS-IS login: banner, then the logresp; records what is sent."""

    def __init__(self):
        self.sent: list[bytes] = []
        self._replies = [b"# javAPRSSrvr\r\n", b"# logresp N0CALL-9 verified\r\n"]

    def settimeout(self, t):
        pass

    def recv(self, n):
        return self._replies.pop(0)

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        pass


class TestFilterAfterReconnect:
    def _connect(self, monkeypatch, sink) -> _Conn:
        import rigtop.sinks.aprsis as mod

        conn = _Conn()
        monkeypatch.setattr(mod.socket, "create_connection", lambda *a, **k: conn)
        sink._connect()
        return conn

    def test_the_automatic_range_filter_is_sent_again_on_a_new_session(self, monkeypatch):
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        s._auto_filter = "r/59.3/18.1/200"
        conn = self._connect(monkeypatch, s)
        assert conn.sent[-1] == b"#filter r/59.3/18.1/200\r\n"

    def test_a_configured_filter_rides_on_the_login_and_is_not_overridden(self, monkeypatch):
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1", aprs_filter="r/1/2/3")
        s._auto_filter = "r/59.3/18.1/200"  # even if one was derived earlier
        conn = self._connect(monkeypatch, s)
        assert b"filter r/1/2/3" in conn.sent[0]
        assert len(conn.sent) == 1  # nothing after the login

    def test_no_filter_is_invented_before_the_first_beacon(self, monkeypatch):
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        conn = self._connect(monkeypatch, s)
        assert len(conn.sent) == 1

    def test_the_first_beacon_remembers_the_filter_it_derives(self):
        sock = HangUpSock()
        sock.sendall = lambda data: None  # type: ignore[method-assign]
        s = _sink(sock)
        s._last_beacon = -1e9
        s.send(SimpleNamespace(lat=59.33, lon=18.06, alt=None, speed=None, course=None), "JO99")
        assert s._auto_filter == "r/59.3/18.1/200"
