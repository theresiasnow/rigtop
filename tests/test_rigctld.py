"""Tests for RigctldSource framing / serialization against a fake rigctld server."""

from __future__ import annotations

import socket
import threading
import time
from unittest.mock import MagicMock

import pytest

from rigtop.sources.rigctld import MAX_REPLY_BYTES, RigctldSource, optional_read

POSITION = "+\\get_position"

REPLIES: dict[str, str] = {
    "+\\get_freq": "get_freq:\nFrequency: 145500000\nRPRT 0\n",
    "+\\get_mode": "get_mode:\nMode: FM\nPassband: 15000\nRPRT 0\n",
    "+\\get_ptt": "get_ptt:\nPTT: 0\nRPRT 0\n",
    "+F 145600000": "set_freq: 145600000\nRPRT 0\n",
    "+F 1": "set_freq: 1\nRPRT -1\n",
    "+T 0": "set_ptt: 0\nRPRT 0\n",
}

LEVEL_REPLIES: dict[str, str] = {
    "+\\get_level ALC": "get_level: ALC\nLevel Value: 0.25\nRPRT 0\n",
    "+\\get_level SWR": "get_level: SWR\nLevel Value: 1.5\nRPRT 0\n",
    "+\\get_level STRENGTH": "get_level: STRENGTH\nLevel Value: -12\nRPRT 0\n",
}


class FakeRigctld:
    """Tiny TCP server speaking the rigctld extended protocol.

    Fault options (each names the command it applies to, or a set of commands):

    * ``chunk`` / ``per_line`` + ``delay`` - fragment every reply, either into fixed-size
      pieces or one reply *line* per fragment (so a fragment ends on an interior ``\\n``).
    * ``hang_on``  - half the reply, then silence (connection stays open for a while).
    * ``drop_on``  - a few bytes of the reply, then the connection is closed.
    * ``silent_on`` - no reply at all and the connection stays open (what a real rigctld
      does for ``+\\get_position`` on a rig without position support).
    * ``flood_on`` - an endless stream of lines that never contains ``RPRT``.
    """

    def __init__(
        self,
        replies=None,
        chunk=0,
        delay=0.0,
        per_line=False,
        hang_on=None,
        drop_on=None,
        silent_on=(),
        flood_on=None,
    ):
        self.replies = dict(REPLIES if replies is None else replies)
        self.chunk = chunk  # >0 → send replies in fragments of this many bytes
        self.per_line = per_line  # True → every reply line is its own fragment
        self.delay = delay  # pause between fragments
        self.hang_on = hang_on  # command that gets only a partial reply, then silence
        self.drop_on = drop_on  # command on which the connection is closed mid-reply
        self.silent_on = set(silent_on)  # commands that get no reply at all
        self.flood_on = flood_on  # command answered with > MAX_REPLY_BYTES and no RPRT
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
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _send_reply(self, conn, reply: bytes):
        if self.per_line:
            parts = reply.splitlines(keepends=True)
        elif self.chunk:
            parts = [reply[i : i + self.chunk] for i in range(0, len(reply), self.chunk)]
        else:
            parts = [reply]
        for i, part in enumerate(parts):
            conn.sendall(part)
            if self.delay and i < len(parts) - 1:
                time.sleep(self.delay)

    @staticmethod
    def _flood(conn):
        block = b"x" * 1023 + b"\n"
        for _ in range(2 * MAX_REPLY_BYTES // len(block) + 1):
            conn.sendall(block)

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
                    if cmd in self.silent_on:
                        continue
                    if cmd == self.flood_on:
                        self._flood(conn)
                        continue
                    reply = self.replies.get(cmd, "RPRT -11\n").encode()
                    if cmd == self.hang_on:
                        conn.sendall(reply[: len(reply) // 2])
                        time.sleep(2)
                        return
                    if cmd == self.drop_on:
                        conn.sendall(reply[:5])
                        return
                    self._send_reply(conn, reply)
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
        # Fragments end mid-line; the reply must still be read through to "RPRT".
        _, rig = make_rig(chunk=7, delay=0.01)
        assert rig.get_frequency() == "145500000"

    def test_fragment_ending_on_interior_newline_does_not_end_the_reply(self, make_rig):
        # Every fragment is a whole line, so the first one ends exactly on "\n" with
        # no "RPRT" yet.  The old "stop at the first newline" logic returned there.
        _, rig = make_rig(per_line=True, delay=0.02)
        assert rig.get_frequency() == "145500000"
        assert rig.get_mode_and_passband() == ("FM", 15000)
        assert rig.get_ptt() is False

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


def _hammer(rig, iterations=40, join_timeout=30.0):
    """Run poll- and control-style commands from three threads against one rig.

    Returns ``(errors, alive)``: every failure inside a worker (wrong value *or*
    exception) is recorded in ``errors`` and ``alive`` lists workers that never finished.
    """
    errors: list[str] = []
    stop = threading.Event()

    def check(label, got, expected):
        if got != expected:
            errors.append(f"{label}: {got!r} != {expected!r}")
            stop.set()

    def poll():
        check("mode", rig.get_mode_and_passband(), ("FM", 15000))

    def control():
        check("freq", rig.get_frequency(), "145500000")
        check("set", rig.set_freq(145_600_000), True)

    def ptt():
        check("ptt", rig.get_ptt(), False)

    def worker(step):
        try:
            for _ in range(iterations):
                if stop.is_set():
                    return
                step()
        except BaseException as exc:  # a dying worker must show up as an error
            errors.append(f"{step.__name__}: {type(exc).__name__}: {exc}")
            stop.set()

    threads = [
        threading.Thread(target=worker, args=(step,), daemon=True) for step in (poll, control, ptt)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=join_timeout)
    return errors, [t.name for t in threads if t.is_alive()]


class TestSerialization:
    def test_concurrent_poll_and_control_do_not_mix_replies(self, make_rig):
        # One reply line per fragment: without the lock a second thread's recv()
        # takes lines that belong to the first thread's reply.
        srv, rig = make_rig(timeout=3.0, per_line=True, delay=0.001)
        errors, alive = _hammer(rig)
        assert alive == []
        assert errors == []
        assert len(srv.commands) == 40 * 4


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

    def test_oversize_reply_raises_connection_error_and_drops_socket(self, make_rig):
        srv, rig = make_rig(timeout=5.0, flood_on="+\\get_freq")
        with pytest.raises(ConnectionError, match="too large"):
            rig.get_frequency()
        assert rig.connections()[0]["status"] == "closed"
        # The flood is not left in the stream: the next command gets a fresh connection.
        assert rig.get_ptt() is False
        assert srv.connections == 2


class TestPositionSilence:
    """Real rigctld sends NO reply to +\\get_position on rigs without position support."""

    def test_silence_returns_none(self, make_rig):
        srv, rig = make_rig(timeout=0.3, silent_on={POSITION})
        assert rig.get_position() is None
        assert srv.commands == [POSITION]

    def test_second_call_sends_nothing(self, make_rig):
        srv, rig = make_rig(timeout=0.3, silent_on={POSITION})
        assert rig.get_position() is None
        assert rig.get_position() is None
        # A round trip on the same session: any stray get_position sent by the second
        # call would have reached the server before this command.
        assert rig.get_frequency() == "145500000"
        assert srv.commands.count(POSITION) == 1

    def test_following_command_still_works_after_the_timeout(self, make_rig):
        srv, rig = make_rig(timeout=0.3, silent_on={POSITION})
        assert rig.get_position() is None
        assert rig.get_frequency() == "145500000"
        assert srv.connections == 2  # the timed-out socket was dropped, not reused

    def test_reconnect_asks_again(self, make_rig):
        srv, rig = make_rig(timeout=0.3, silent_on={POSITION})
        assert rig.get_position() is None
        rig.reconnect()
        assert rig.get_position() is None
        assert srv.commands.count(POSITION) == 2

    def test_connect_asks_again(self, make_rig):
        srv, rig = make_rig(timeout=0.3, silent_on={POSITION})
        assert rig.get_position() is None
        rig.connect()
        assert rig.get_position() is None
        assert srv.commands.count(POSITION) == 2

    def test_poll_shaped_sequence_completes_with_values(self, make_rig):
        srv, rig = make_rig(timeout=0.5, silent_on={POSITION})
        for _ in range(2):
            assert rig.get_ptt() is False
            assert rig.get_position() is None
            assert rig.get_frequency() == "145500000"
            assert rig.get_mode_and_passband() == ("FM", 15000)
        assert srv.commands.count(POSITION) == 1

    def test_supported_position_is_parsed_and_asked_every_time(self, make_rig):
        replies = {
            POSITION: "get_position:\nLatitude: 59.3\nLongitude: 18.0\nAltitude: 10.0\nRPRT 0\n"
        }
        srv, rig = make_rig(replies=replies)
        for _ in range(2):
            pos = rig.get_position()
            assert pos is not None
            assert (pos.lat, pos.lon, pos.alt) == (59.3, 18.0, 10.0)
        assert srv.commands.count(POSITION) == 2

    def test_connection_error_propagates_and_does_not_disable_position(self, make_rig):
        srv, rig = make_rig(drop_on=POSITION)
        with pytest.raises(ConnectionError):
            rig.get_position()
        with pytest.raises(ConnectionError):
            rig.get_position()
        assert srv.commands.count(POSITION) == 2


def _raiser(exc):
    def fn(*_args):
        raise exc

    return fn


class TestOptionalRead:
    def test_returns_the_value(self):
        assert optional_read(lambda a, b: a + b, 1, 2, default=99) == 3

    def test_timeout_returns_default(self):
        assert optional_read(_raiser(TimeoutError("slow")), default=("x", None)) == ("x", None)

    def test_timeout_default_is_none(self):
        assert optional_read(_raiser(TimeoutError("slow"))) is None

    def test_connection_error_propagates(self):
        with pytest.raises(ConnectionError):
            optional_read(_raiser(ConnectionError("down")), default=0)

    def test_other_oserror_propagates(self):
        with pytest.raises(OSError, match="boom"):
            optional_read(_raiser(OSError("boom")), default=0)

    def test_slow_rig_read_falls_back_to_default_then_recovers(self, make_rig):
        _, rig = make_rig(timeout=0.3, silent_on={"+\\get_freq"})
        assert optional_read(rig.get_frequency, default="n/a") == "n/a"
        assert optional_read(rig.get_ptt, default="n/a") is False

    def test_dead_link_is_not_swallowed(self, make_rig):
        _, rig = make_rig(drop_on="+\\get_freq")
        with pytest.raises(ConnectionError):
            optional_read(rig.get_frequency, default="n/a")


class TestMeters:
    def test_all_levels_returned(self, make_rig):
        _, rig = make_rig(replies=LEVEL_REPLIES)
        assert rig.get_meters(["ALC", "SWR", "STRENGTH"]) == {
            "ALC": 0.25,
            "SWR": 1.5,
            "STRENGTH": -12.0,
        }

    def test_timeout_on_one_level_skips_only_that_level(self, make_rig):
        srv, rig = make_rig(timeout=0.3, replies=LEVEL_REPLIES, silent_on={"+\\get_level SWR"})
        assert rig.get_meters(["ALC", "SWR", "STRENGTH"]) == {"ALC": 0.25, "STRENGTH": -12.0}
        assert srv.commands == [
            "+\\get_level ALC",
            "+\\get_level SWR",
            "+\\get_level STRENGTH",
        ]

    def test_connection_error_propagates(self, make_rig):
        _, rig = make_rig(replies=LEVEL_REPLIES, drop_on="+\\get_level SWR")
        with pytest.raises(ConnectionError):
            rig.get_meters(["ALC", "SWR", "STRENGTH"])


class TestLifecycle:
    def test_command_after_close_raises(self, make_rig):
        srv, rig = make_rig()
        assert rig.get_ptt() is False  # round trip: the server has accepted the session
        rig.close()
        with pytest.raises(ConnectionError):
            rig.get_ptt()
        assert rig.connections()[0]["status"] == "closed"
        assert srv.connections == 1

    def test_set_after_close_returns_false(self, make_rig):
        _, rig = make_rig()
        rig.close()
        assert rig.set_freq(145_600_000) is False

    def test_reconnect_after_close_raises_and_stays_closed(self, make_rig):
        srv, rig = make_rig()
        assert rig.get_ptt() is False  # round trip: the server has accepted the session
        rig.close()
        with pytest.raises(ConnectionError):
            rig.reconnect()
        assert rig.connections()[0]["status"] == "closed"
        with pytest.raises(ConnectionError):
            rig.get_ptt()  # reconnect() must not have re-enabled auto-reconnect
        assert srv.connections == 1

    def test_reconnect_without_connect_raises(self):
        rig = RigctldSource("127.0.0.1", 1)
        with pytest.raises(ConnectionError):
            rig.reconnect()

    def test_connect_after_close_re_enables_commands_and_reconnect(self, make_rig):
        srv, rig = make_rig()
        rig.close()
        rig.connect()
        assert rig.get_ptt() is False
        rig.reconnect()
        assert rig.get_ptt() is False
        assert srv.connections == 3

    def test_reconnect_starts_our_rigctld_again_first(self, make_rig):
        srv, rig = make_rig()
        assert rig.reconnect() is False
        assert rig.get_ptt() is False  # round trip: the server has counted this session
        rig.revive = lambda: srv.connections == 2  # asked before the new session is opened
        assert rig.reconnect() is True
        assert rig.get_ptt() is False

    def test_a_rigctld_that_cannot_start_is_a_connection_error(self, make_rig):
        _, rig = make_rig()
        rig.revive = MagicMock(side_effect=RuntimeError("exited immediately"))
        with pytest.raises(ConnectionError, match="exited immediately"):
            rig.reconnect()
        rig.revive.reset_mock()
        rig.close()
        with pytest.raises(ConnectionError):
            rig.reconnect()
        rig.revive.assert_not_called()  # rigtop is closing

    def test_reconnect_while_connected_opens_a_new_session(self, make_rig):
        srv, rig = make_rig()
        rig.reconnect()
        assert rig.get_ptt() is False
        assert srv.connections == 2


class _BrokenSock:
    """Stands in for a socket whose peer has gone away."""

    def __init__(self):
        self.sends = 0
        self.closed = False

    def sendall(self, _data):
        self.sends += 1
        raise BrokenPipeError

    def close(self):
        self.closed = True


class TestSendRetry:
    def test_sendall_failure_reopens_and_retries_once(self, make_rig):
        srv, rig = make_rig()
        stub = _BrokenSock()
        real = rig._sock
        rig._sock = stub
        real.close()
        assert rig.get_frequency() == "145500000"
        assert stub.sends == 1
        assert stub.closed is True
        assert srv.connections == 2
        assert srv.commands == ["+\\get_freq"]  # the dead socket delivered nothing
