"""Tracking one pass: a fake rig and a fake orbit, no threads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from rigtop.config import SatChannelConfig
from rigtop.sat_tracker import RESTORE_ATTEMPTS, SatTracker, TrackState
from rigtop.satellites import Look
from rigtop.sources import Position

T0 = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
HERE = Position(lat=59.33, lon=18.07)
APRS = SatChannelConfig(sat="ISS", norad=25544, name="aprs", freq=437.825, packet=True)
VOICE = SatChannelConfig(sat="ISS", norad=25544, name="voice", freq=437.800)
CW = SatChannelConfig(sat="RS-44", norad=44909, name="beacon", freq=435.605, mode="CW")
OLD = (144_800_000, "PKTFM")


class Sky:
    """Up from t=10 to t=610 s; range rate goes from -7 to +7 km/s."""

    def look(self, observer, when):
        s = (when - T0).total_seconds()
        return Look(
            az=0, el=10 if 10 <= s <= 610 else -10, range_km=1000, range_rate=(s - 310) / 300 * 7
        )


class Rig:
    def __init__(self, log):
        self.log = log
        self.freq, self.mode = OLD
        self.ptt: bool | None = False
        self.accepts = lambda hz: True
        self.fail: set[str] = set()

    def _io(self, name):
        if name in self.fail:
            raise TimeoutError(name)

    def get_ptt(self):
        self._io("get_ptt")
        return self.ptt

    def get_frequency(self):
        return str(self.freq)

    def get_mode(self):
        return self.mode

    def set_freq(self, hz):
        self._io("set_freq")
        assert self.ptt is False, "retuned while transmitting"
        if not self.accepts(hz):
            return False
        self.log.append(("freq", hz))
        self.freq = hz
        return True

    def set_mode(self, mode):
        self._io("set_mode")
        self.log.append(("mode", mode))
        self.mode = mode
        return True


class Setup:
    def __init__(self):
        self.log = []
        self.rig = Rig(self.log)
        self.quiet_error = None
        self.tracker = SatTracker(
            self.rig,
            lambda norad: Sky(),
            lambda: HERE,
            quiet=self._quiet,
            unquiet=lambda restored: self.log.append(("unquiet", restored)),
        )

    def _quiet(self, ch):
        self.log.append(("quiet", ch.name))
        if self.quiet_error:
            raise self.quiet_error

    def at(self, second):
        self.tracker.tick(T0 + timedelta(seconds=second))

    @property
    def rig_state(self):
        return self.rig.freq, self.rig.mode

    def said(self, text):
        return any(text in message for _, message in self.tracker.events)


@pytest.fixture
def s():
    return Setup()


def test_a_whole_pass(s):
    s.tracker.arm(APRS)
    s.at(0)
    assert s.rig_state == OLD
    assert s.log == []
    s.at(10)
    # The modem is silenced before the rig moves.
    assert [entry[0] for entry in s.log] == ["quiet", "freq", "mode"]
    assert s.rig_state == (437_835_220, "FM")
    worst = 0.0
    for second in range(11, 611):
        s.at(second)
        true = 437.825e6 * (1 - (second - 310) / 300 * 7 / 299792.458)
        worst = max(worst, abs(s.rig.freq - true))
    assert worst < 520
    assert sum(1 for e in s.log if e[0] == "freq") < 50  # not one command per second
    assert s.rig.freq < 437_825_000
    s.at(611)
    assert s.rig_state == OLD
    # Back on the old frequency before the modem may transmit again.
    assert s.log[-3:] == [("freq", OLD[0]), ("mode", OLD[1]), ("unquiet", True)]
    assert s.tracker.state is TrackState.IDLE
    before = list(s.log)
    s.at(100)
    assert s.log == before  # one pass only


def test_cw_is_followed_closely(s):
    s.tracker.arm(CW)
    worst = 0.0
    for second in range(10, 200):
        s.at(second)
        true = 435.605e6 * (1 - (second - 310) / 300 * 7 / 299792.458)
        worst = max(worst, abs(s.rig.freq - true))
    assert worst <= 26


@pytest.mark.parametrize("ptt", [True, None])
def test_never_retunes_unless_receiving(s, ptt):
    s.tracker.arm(APRS)
    s.rig.ptt = ptt
    s.at(10)
    assert s.log == []
    assert s.tracker.note
    s.rig.ptt = False
    s.at(11)
    assert s.tracker.state is TrackState.TRACKING
    n = len(s.log)
    s.rig.ptt = ptt
    s.at(300)
    s.at(620)
    assert len(s.log) == n
    s.rig.ptt = False
    s.at(621)
    assert s.rig_state == OLD


def test_stop_restores(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.tracker.stop()
    assert s.rig_state == OLD
    assert s.tracker.state is TrackState.IDLE


def test_stop_during_tx_is_not_forgotten(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.rig.ptt = True
    s.tracker.stop()
    assert s.said("as soon as it is receiving")
    for second in range(21, 100):
        s.at(second)
    assert s.tracker.state is TrackState.TRACKING
    s.rig.ptt = False
    s.at(100)
    assert s.rig_state == OLD


def test_stop_while_armed_touches_nothing(s):
    s.tracker.arm(APRS)
    s.tracker.stop()
    s.at(20)
    assert s.log == []


def test_turning_the_knob_ends_tracking_and_keeps_the_modem_quiet(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.rig.freq = 433_500_000
    s.at(21)
    assert s.rig.freq == 433_500_000
    assert s.log[-1] == ("unquiet", False)
    assert s.tracker.state is TrackState.IDLE


def test_rig_without_the_band_keeps_its_mode(s):
    s.rig.accepts = lambda hz: hz < 60_000_000
    s.tracker.arm(APRS)
    s.at(20)
    assert s.rig_state == OLD
    assert s.log[-1] == ("unquiet", True)
    assert s.tracker.state is TrackState.IDLE


def test_does_not_tune_when_the_modem_cannot_be_silenced(s):
    s.quiet_error = RuntimeError("still running")
    s.tracker.arm(APRS)
    s.at(20)
    assert s.rig_state == OLD
    assert s.tracker.state is TrackState.IDLE
    assert s.said("still running")


@pytest.mark.parametrize("lost", ["set_freq", "set_mode"])
def test_a_lost_command_at_the_start_is_repeated(s, lost):
    s.tracker.arm(APRS)
    s.rig.fail = {lost}
    with pytest.raises(OSError):
        s.at(10)
    s.rig.fail = set()
    s.at(11)
    assert s.rig.mode == "FM"
    assert s.rig.freq > 437_800_000
    s.at(611)
    assert s.rig_state == OLD


def test_restoring_is_retried_when_the_rig_is_away(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.rig.fail = {"set_freq"}
    for second in range(611, 615):
        with pytest.raises(OSError):
            s.at(second)
    s.rig.fail = set()
    s.at(615)
    assert s.rig_state == OLD
    assert s.log[-1] == ("unquiet", True)


def test_restoring_gives_up_in_the_end_with_the_modem_quiet(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.rig.fail = {"set_freq"}
    for second in range(RESTORE_ATTEMPTS):
        with pytest.raises(OSError):
            s.at(611 + second)
    assert s.tracker.state is TrackState.IDLE
    assert s.log[-1] == ("unquiet", False)
    assert s.said("NOT restored")


def test_changing_channel_keeps_the_original_frequency(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.tracker.arm(VOICE)
    s.at(21)
    assert abs(s.rig.freq - 437_800_000) < 11_000
    assert s.rig.freq != 437_825_000
    assert ("quiet", "voice") in s.log
    s.at(611)
    assert s.rig_state == OLD


def test_another_satellite_is_refused_while_tracking(s):
    s.tracker.arm(APRS)
    s.at(20)
    s.tracker.arm(CW)
    assert s.tracker.channel is APRS


def test_keying_up_while_the_modem_is_switched_holds_the_first_tune(s):
    def slow_switch(ch):
        s.log.append(("quiet", ch.name))
        s.rig.ptt = True  # the operator keys up during the seconds this takes

    s.tracker._quiet = slow_switch
    s.tracker.arm(APRS)
    s.at(10)
    s.at(11)
    assert s.rig_state == OLD
    assert s.log == [("quiet", "aprs")]
    s.rig.ptt = False
    s.at(12)
    assert s.rig.mode == "FM"
    assert s.rig.freq > 437_825_000
    s.at(611)
    assert s.rig_state == OLD


def test_a_rig_that_was_never_moved_is_not_restored(s):
    s.tracker._quiet = lambda ch: setattr(s.rig, "ptt", True)
    s.tracker.arm(APRS)
    s.at(10)
    s.rig.freq = 145_500_000  # the operator's own choice while tuning was on hold
    s.rig.ptt = False
    s.at(611)
    assert s.rig.freq == 145_500_000
    assert s.log == [("unquiet", True)]
    assert s.tracker.state is TrackState.IDLE


def test_waits_until_the_old_frequency_is_known(s):
    s.rig.freq = 0  # get_frequency could not be read
    s.tracker.arm(APRS)
    s.at(10)
    assert s.log == []
    assert "frequency" in s.tracker.note
    s.rig.freq = OLD[0]
    s.at(11)
    assert s.tracker.state is TrackState.TRACKING
    s.at(611)
    assert s.rig_state == OLD
