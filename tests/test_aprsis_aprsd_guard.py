"""While [aprsd] owns messaging, the legacy APRS-IS sink must not ack, send or retry."""

from __future__ import annotations

from types import SimpleNamespace

from rigtop import cli
from rigtop.sinks.aprsis import AprsIsSink
from rigtop.sinks.tui import MessageBuffer


class FakeSock:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)


def _sink() -> tuple[AprsIsSink, FakeSock]:
    sock = FakeSock()
    s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
    s._sock = sock
    s._connected = True
    s.msg_buffer = MessageBuffer()
    return s, sock


def _incoming(s: AprsIsSink, body: str) -> None:
    s._handle_message(f"W1AW>APRS,TCPIP*::{'N0CALL-9':<9}:{body}")


class TestMutedSink:
    def test_default_still_acks_inbound_message(self):
        # Control: proves the guard tests below could fail.
        s, sock = _sink()
        _incoming(s, "hello{42")
        assert sock.sent == [b"N0CALL-9>APRS,TCPIP*::W1AW     :ack42\r\n"]

    def test_muted_sink_does_not_ack_inbound_message(self):
        s, sock = _sink()
        s.disable_messaging()
        _incoming(s, "hello{42")
        assert sock.sent == []

    def test_muted_sink_does_not_send(self):
        s, sock = _sink()
        s.disable_messaging()
        assert s.send_message("W1AW", "hi") is None
        assert sock.sent == []
        assert s._pending_acks == {}

    def test_muted_sink_does_not_retry_earlier_pending(self):
        s, sock = _sink()
        msgno = s.send_message("W1AW", "hi")
        assert msgno is not None
        sock.sent.clear()
        dest, text, retries, _t = s._pending_acks[msgno]
        s._pending_acks[msgno] = (dest, text, retries, 0.0)  # due now
        s.disable_messaging()
        s._retry_pending()
        assert sock.sent == []
        assert s._pending_acks == {}

    def test_retry_loop_itself_is_gated(self):
        # Entry gate, independent of disable_messaging() clearing the pending dict.
        s, sock = _sink()
        msgno = s.send_message("W1AW", "hi")
        sock.sent.clear()
        s._pending_acks[msgno] = ("W1AW", "hi", 3, 0.0)
        s._messaging_enabled = False
        s._retry_pending()
        assert sock.sent == []

    def test_muted_sink_still_beacons(self):
        s, sock = _sink()
        s.disable_messaging()
        s._last_beacon = -1e9  # monotonic() can be small on a fresh CI runner
        pos = SimpleNamespace(lat=59.33, lon=18.06, alt=None, speed=None, course=None)
        s.send(pos, "JO99")
        beacons = [p for p in sock.sent if p.startswith(b"N0CALL-9>APRS,TCPIP*:!")]
        assert len(beacons) == 1


class TestHandMessagingToAprsd:
    def test_mutes_every_sink_that_supports_it(self):
        a, _ = _sink()
        b, _ = _sink()
        plain = SimpleNamespace()
        assert cli._hand_messaging_to_aprsd([a, plain, b]) == 2
        assert a._messaging_enabled is False
        assert b._messaging_enabled is False

    def test_no_aprsis_sink_is_a_noop(self):
        assert cli._hand_messaging_to_aprsd([SimpleNamespace()]) == 0
