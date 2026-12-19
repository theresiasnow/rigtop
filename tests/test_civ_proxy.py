"""CI-V proxy must ACK a set command only when rigctld confirmed it with ``RPRT 0``."""

from __future__ import annotations

import pytest

from rigtop.sinks.civ_proxy import (
    CTRL_ADDR,
    CivProxySink,
    _ack_frame,
    _freq_to_bcd,
    _mode_to_bytes,
    _nak_frame,
)
from tests.test_rigctld import FakeRigctld

REPLIES = {
    "+F 145600000": "set_freq: 145600000\nRPRT 0\n",
    "+M FM 0": "set_mode: FM 0\nRPRT 0\n",
    "+T 1": "set_ptt: 1\nRPRT 0\n",
    "+T 0": "set_ptt: 0\nRPRT 0\n",
}
FREQ = _freq_to_bcd(145_600_000)
MODE = _mode_to_bytes("FM")
PTT_ON = bytes([0x00, 0x01])
PTT_OFF = bytes([0x00, 0x00])


@pytest.fixture
def servers():
    made: list[FakeRigctld] = []

    def make(**kw):
        srv = FakeRigctld(replies=kw.pop("replies", REPLIES), **kw)
        made.append(srv)
        return srv

    yield make
    for srv in made:
        srv.close()


def _proxy(srv: FakeRigctld | None, timeout: float = 0.4) -> CivProxySink:
    sink = CivProxySink(port=srv.port if srv else 1, rig_addr=0xA4)
    sink._rigctld.timeout = timeout
    if srv is not None:
        sink._rigctld.connect()
    return sink


def _ack(sink):
    return _ack_frame(CTRL_ADDR, sink.rig_addr)


def _nak(sink):
    return _nak_frame(CTRL_ADDR, sink.rig_addr)


class TestConfirmedCommands:
    def test_confirmed_commands_are_acked_and_cached(self, servers):
        srv = servers()
        sink = _proxy(srv)
        assert sink._handle_ptt(PTT_ON, CTRL_ADDR) == _ack(sink)
        assert sink._ptt is True
        assert sink._handle_set_freq(FREQ, CTRL_ADDR) == _ack(sink)
        assert sink._freq_hz == 145_600_000
        assert sink._handle_set_mode(MODE, CTRL_ADDR) == _ack(sink)
        assert sink._mode == "FM"
        assert srv.commands == ["+T 1", "+F 145600000", "+M FM 0"]

    def test_fragmented_replies_leave_no_stale_line_for_the_next_command(self, servers):
        # One reply line per TCP fragment: the first fragment ends on an interior "\n".
        srv = servers(per_line=True, delay=0.05)
        sink = _proxy(srv)
        assert sink._handle_ptt(PTT_ON, CTRL_ADDR) == _ack(sink)
        assert sink._handle_ptt(PTT_OFF, CTRL_ADDR) == _ack(sink)
        assert sink._handle_set_freq(FREQ, CTRL_ADDR) == _ack(sink)
        assert srv.commands == ["+T 1", "+T 0", "+F 145600000"]
        assert sink._ptt is False


class TestUnconfirmedCommandsAreNeverAcked:
    """Transmit safety: no ACK, and no cached state change, unless rigctld said RPRT 0."""

    @pytest.mark.parametrize(
        "fault",
        [
            {"silent_on": ("+T 1",)},  # rigctld never answers
            {"hang_on": "+T 1"},  # half a reply, then silence
            {"drop_on": "+T 1"},  # connection lost mid-reply
            {"replies": {"+T 1": "set_ptt: 1\nRPRT -1\n"}},  # rigctld reports an error
        ],
        ids=["silent", "hang", "drop", "rprt-error"],
    )
    def test_ptt_on_without_rprt_0_is_nak(self, servers, fault):
        sink = _proxy(servers(**fault))
        assert sink._handle_ptt(PTT_ON, CTRL_ADDR) == _nak(sink)
        assert sink._ptt is False

    def test_freq_and_mode_without_rprt_0_are_nak(self, servers):
        srv = servers(silent_on=("+F 145600000", "+M FM 0"))
        sink = _proxy(srv)
        before = (sink._freq_hz, sink._mode)
        assert sink._handle_set_freq(FREQ, CTRL_ADDR) == _nak(sink)
        assert sink._handle_set_mode(MODE, CTRL_ADDR) == _nak(sink)
        assert (sink._freq_hz, sink._mode) == before

    def test_no_rigctld_connection_naks_every_set(self):
        sink = _proxy(None)
        assert sink._handle_ptt(PTT_ON, CTRL_ADDR) == _nak(sink)
        assert sink._handle_set_freq(FREQ, CTRL_ADDR) == _nak(sink)
        assert sink._handle_set_mode(MODE, CTRL_ADDR) == _nak(sink)
        assert sink._ptt is False

    def test_late_reply_to_a_timed_out_command_is_not_taken_for_the_next(self, servers):
        # +T 1 times out; its late "RPRT 0" must not be attributed to +T 0.
        srv = servers(hang_on="+T 1")
        sink = _proxy(srv)
        assert sink._handle_ptt(PTT_ON, CTRL_ADDR) == _nak(sink)
        assert sink._handle_ptt(PTT_OFF, CTRL_ADDR) == _ack(sink)
        assert srv.commands == ["+T 1", "+T 0"]
