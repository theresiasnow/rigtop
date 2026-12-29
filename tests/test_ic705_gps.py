"""The IC-705's own GPS, read with CI-V 23 00 through rigctld's send_raw."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from rigtop import cli
from rigtop.config import Config, RigConfig, RigctldConfig
from rigtop.sources import icom_civ, icom_gps
from rigtop.sources import rigctld as rigctld_module
from rigtop.sources.rigctld import RigctldSource
from tests.test_rigctld import FakeRigctld

ASK = icom_civ.question(0xA4, icom_gps.READ_POSITION)
EMPTY = "+l STRENGTH"  # makes Hamlib empty its buffer
LAT, LON, ALT = "5919800001", "001804200001", "00028001"  # 59 19.800 N, 018 04.200 E, -28.0 m
REST = "0123000105"  # course and speed
UTC_1, UTC_2 = "20261228193400", "20261228193401"
HEADER = "fefee0a42300"


def reply(frame_hex: str, code: int = 0) -> str:
    """What rigctld 4.7.2 answers: seen with a simulated IC-705 behind the real program."""
    listed = " ".join(f"0x{b:02x}" for b in bytes.fromhex(frame_hex))
    return f"send_raw: 0xFD ...\nSend raw answer: {listed} \nRPRT {code}\n"


def gps(lat=LAT, lon=LON, alt=ALT, rest=REST, utc=UTC_1) -> str:
    return reply(HEADER + lat + lon + alt + rest + utc + "fd")


def data(resp: str) -> bytes | None:
    return icom_gps.reply_data(icom_civ.answer(resp, 0xA4, icom_gps.READ_POSITION))


def decode(**kw):
    return icom_gps.decode(data(gps(**kw)))


class TestDecode:
    def test_a_fix(self):
        fix = decode()
        assert fix.lat == pytest.approx(59.33)
        assert fix.lon == pytest.approx(18.07)
        assert fix.alt == -28.0
        assert fix.utc == datetime(2026, 12, 28, 19, 34, 0, tzinfo=UTC)

    def test_south_and_west(self):
        fix = decode(lat="3352123000", lon="015112456000")
        assert fix.lat == pytest.approx(-(33 + 52.123 / 60))
        assert fix.lon == pytest.approx(-(151 + 12.456 / 60))

    def test_no_altitude_is_still_a_fix(self):
        assert decode(alt="ffffffff").alt is None

    @pytest.mark.parametrize(
        "bad",
        [
            {"lat": "ff" * 5},
            {"lon": "ff" * 6},
            {"utc": "ff" * 7},  # a position without GPS time is not a live fix
            {"utc": "20261328193400"},
            {"lat": "5960000001"},  # 60 minutes
            {"lat": "9100000001"},
            {"lon": "018100000001"},
            {"lat": "5919800002"},  # neither north nor south
            {"lon": "00180420000a"},
            {"lat": "59a9800001"},
            {"lat": "0000000001", "lon": "000000000001"},
        ],
    )
    def test_anything_else_is_no_fix(self, bad):
        assert decode(**bad) is None


class TestReplyData:
    @pytest.mark.parametrize(
        "frame",
        [
            "fefea4e02300fd",  # our own question: CI-V USB Echo Back is on
            "fefe00a4000000500045fd",  # the dial was turned
            "fefee0a4fafd",  # the rig refused
            HEADER + "00" * 26 + "fd",  # one byte short
            "",
        ],
    )
    def test_other_frames_are_not_positions(self, frame):
        assert data(reply(frame)) is None

    def test_an_error_or_junk_is_not_a_position(self):
        assert data("send_raw: 0xFD ...\nRPRT -5\n") is None
        assert data("Send raw answer: 0xzz 0x100\nRPRT 0\n") is None


@pytest.fixture
def clock(monkeypatch):
    c = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(rigctld_module, "_gps_clock", lambda: c.now)
    return c


@pytest.fixture
def make_rig():
    made = []

    def _make(answer, **kw):
        srv = FakeRigctld(replies={ASK: answer, "+\\get_ptt": "get_ptt:\nPTT: 0\nRPRT 0\n"}, **kw)
        rig = RigctldSource("127.0.0.1", srv.port, timeout=0.5, ic705=True)
        rig.connect()
        made.append((srv, rig))
        return srv, rig

    yield _make
    for srv, rig in made:
        rig.close()
        srv.close()


class TestSource:
    def test_reads_the_rigs_position_and_never_asks_hamlib_for_it(self, make_rig):
        srv, rig = make_rig(gps())
        pos = rig.get_position()
        assert (pos.lat, pos.lon, pos.alt) == (pytest.approx(59.33), pytest.approx(18.07), -28.0)
        assert srv.commands == [ASK]

    def test_only_reads(self):
        # 23 00 has no data bytes: the frame cannot change a setting or key the transmitter
        assert ASK == "+\\send_raw 0xFD 0xFE:0xFE:0xA4:0xE0:0x23:0x00:0xFD"

    def test_gps_time_that_stands_still_is_a_lost_lock(self, make_rig, clock):
        srv, rig = make_rig(gps())
        assert rig.get_position() is not None
        clock.now += 9
        assert rig.get_position() is not None
        clock.now += 2
        assert rig.get_position() is None
        srv.replies[ASK] = gps(utc=UTC_2)
        assert rig.get_position() is not None

    def test_another_frame_in_the_way_is_asked_past_once(self, make_rig):
        srv, rig = make_rig(reply("fefe00a4000000500045fd"))
        assert rig.get_position() is None
        assert srv.commands == [ASK, EMPTY] * 2

    def test_echo_back_makes_no_difference(self, make_rig):
        own = "fefea4e02300fd"
        srv, rig = make_rig(reply(own))
        both = ASK.replace("0xFD", "41", 1)  # 7 bytes of echo, 34 of answer
        srv.replies[both] = reply(own + HEADER + LAT + LON + ALT + REST + UTC_1 + "fd")
        assert rig.get_position() is not None
        assert rig.get_position() is not None
        assert srv.commands == [ASK, EMPTY, both, both]

    def test_a_rig_that_does_not_answer_is_left_alone_for_a_while(self, make_rig, clock):
        srv, rig = make_rig("send_raw: 0xFD ...\nRPRT -5\n")
        for _ in range(6):
            assert rig.get_position() is None
        assert srv.commands == [ASK] * 3
        clock.now += 61
        srv.replies[ASK] = gps()
        assert rig.get_position() is not None

    def test_no_fix_is_an_answer_and_keeps_being_asked(self, make_rig):
        srv, rig = make_rig(gps(lat="ff" * 5, lon="ff" * 6, alt="ff" * 4, utc="ff" * 7))
        for _ in range(5):
            assert rig.get_position() is None
        assert len(srv.commands) == 5

    def test_silence_costs_one_timeout_not_one_per_poll(self, make_rig):
        srv, rig = make_rig(gps(), silent_on={ASK})
        assert rig.get_position() is None
        assert rig.get_position() is None
        assert rig.get_ptt() is False
        assert srv.commands.count(ASK) == 1

    def test_reconnect_asks_again(self, make_rig):
        srv, rig = make_rig(gps(), silent_on={ASK})
        assert rig.get_position() is None
        srv.silent_on.clear()
        rig.reconnect()
        assert rig.get_position() is not None

    def test_a_lost_link_still_raises(self, make_rig):
        _, rig = make_rig(gps(), drop_on=ASK)
        with pytest.raises(ConnectionError):
            rig.get_position()


class TestWhichRig:
    @pytest.mark.parametrize(
        ("name", "model", "expected"),
        [
            ("IC-705", 3085, True),
            ("portable", 3085, True),
            ("IC-705", None, True),  # rigctld started elsewhere: go by the name
            ("ic705 home", None, True),
            ("ic-7300", 3073, False),
            ("IC-705", 3073, False),  # the model rigctld is started with decides
            ("default", None, False),
        ],
    )
    def test_is_ic705(self, name, model, expected):
        rigctld = None if model is None else RigctldConfig(model=model, serial_port="COM1")
        cfg = Config(rig=RigConfig(name=name, rigctld=rigctld))
        assert cli._is_ic705(cfg) is expected
