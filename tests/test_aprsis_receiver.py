"""APRS-IS receiver: a server that hangs up must not make the thread spin."""

from __future__ import annotations

import socket
import threading
import time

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
        s._peer_closed(old)
        assert s._sock is new and s.connected
        assert old.closed == 1 and new.closed == 0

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
