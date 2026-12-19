"""Tests for RigctldSource framing / serialization against a fake rigctld server."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from rigtop.sources.rigctld import RigctldSource

REPLIES: dict[str, str] = {
    "+\\get_freq": "get_freq:\nFrequency: 145500000\nRPRT 0\n",
    "+\\get_mode": "get_mode:\nMode: FM\nPassband: 15000\nRPRT 0\n",
    "+\\get_ptt": "get_ptt:\nPTT: 0\nRPRT 0\n",
    "+F 145600000": "set_freq: 145600000\nRPRT 0\n",
    "+F 1": "set_freq: 1\nRPRT -1\n",
    "+T 0": "set_ptt: 0\nRPRT 0\n",
}


class FakeRigctld:
    """Tiny TCP server speaking the rigctld extended protocol."""

    def __init__(self, replies=None, chunk=0, delay=0.0, hang_on=None, drop_on=None):
        self.replies = dict(REPLIES if replies is None else replies)
        self.chunk = chunk  # >0 → send replies in fragments of this many bytes
        self.delay = delay  # pause between fragments
        self.hang_on = hang_on  # command that gets only a partial reply, then silence
        self.drop_on = drop_on  # command on which the connection is closed mid-reply
        self.commands: list[str] = []
        self.connections = 0
        self._srv = socket.socket()
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(5)
        self.port = self._srv.getsockname()[1]
        self._stop = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while not self._stop:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        buf = b""
        try:
            while True:
                data = conn.recv(1024)
                if not data:
                    return
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    cmd = line.decode()
                    self.commands.append(cmd)
                    reply = self.replies.get(cmd, "RPRT -11\n").encode()
                    if cmd == self.hang_on:
                        conn.sendall(reply[: len(reply) // 2])
                        time.sleep(2)
                        return
                    if cmd == self.drop_on:
                        conn.sendall(reply[:5])
                        return
                    if self.chunk:
                        for i in range(0, len(reply), self.chunk):
                            conn.sendall(reply[i : i + self.chunk])
                            time.sleep(self.delay)
                    else:
                        conn.sendall(reply)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop = True
        self._srv.close()


@pytest.fixture
def make_rig():
    made: list[tuple[FakeRigctld, RigctldSource]] = []

    def _make(timeout=2.0, **kw):
        srv = FakeRigctld(**kw)
        rig = RigctldSource("127.0.0.1", srv.port, timeout=timeout)
        rig.connect()
        made.append((srv, rig))
        return srv, rig

    yield _make
    for srv, rig in made:
        rig.close()
        srv.close()


class TestFraming:
    def test_reply_split_across_newlines_is_read_completely(self, make_rig):
        # Each fragment ends mid-reply; old code stopped at the first "\n".
        _, rig = make_rig(chunk=7, delay=0.01)
        assert rig.get_frequency() == "145500000"

    def test_mode_and_passband_from_fragmented_reply(self, make_rig):
        _, rig = make_rig(chunk=3, delay=0.005)
        assert rig.get_mode_and_passband() == ("FM", 15000)

    def test_fragment_boundary_inside_rprt_token(self, make_rig):
        # "RPR" + "T 0\n" must not be mistaken for a complete reply.
        _, rig = make_rig(chunk=1, delay=0.001)
        assert rig.get_ptt() is False

    def test_failed_set_returns_false(self, make_rig):
        _, rig = make_rig()
        assert rig.set_freq(1) is False

    def test_successful_set_returns_true(self, make_rig):
        _, rig = make_rig()
        assert rig.set_freq(145_600_000) is True

    def test_error_reply_to_getter_is_none_not_a_value(self, make_rig):
        _, rig = make_rig(replies={})
        assert rig.get_frequency() is None
        assert rig.get_ptt() is None


class TestSerialization:
    def test_concurrent_poll_and_control_do_not_mix_replies(self, make_rig):
        _, rig = make_rig(chunk=5, delay=0.001)
        errors: list[str] = []

        def poll():
            for _ in range(25):
                if rig.get_mode_and_passband() != ("FM", 15000):
                    errors.append("mode")

        def control():
            for _ in range(25):
                if rig.get_frequency() != "145500000":
                    errors.append("freq")
                if rig.set_freq(145_600_000) is not True:
                    errors.append("set")

        threads = [threading.Thread(target=poll), threading.Thread(target=control)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errors == []


class TestFailures:
    def test_incomplete_reply_times_out_with_error(self, make_rig):
        _, rig = make_rig(timeout=0.3, hang_on="+\\get_freq")
        with pytest.raises(TimeoutError):
            rig.get_frequency()

    def test_timeout_drops_socket_so_stale_reply_cannot_leak(self, make_rig):
        srv, rig = make_rig(timeout=0.3, hang_on="+\\get_freq")
        with pytest.raises(TimeoutError):
            rig.get_frequency()
        # Next command opens a fresh connection and gets its own reply.
        assert rig.get_ptt() is False
        assert srv.connections == 2

    def test_connection_closed_mid_reply_raises(self, make_rig):
        _, rig = make_rig(drop_on="+\\get_freq")
        with pytest.raises(ConnectionError):
            rig.get_frequency()

    def test_set_returns_false_instead_of_raising_when_link_is_down(self, make_rig):
        _, rig = make_rig(timeout=0.3, hang_on="+F 145600000")
        assert rig.set_freq(145_600_000) is False

    def test_not_connected_raises(self):
        rig = RigctldSource("127.0.0.1", 1)
        with pytest.raises(ConnectionError):
            rig.get_frequency()
