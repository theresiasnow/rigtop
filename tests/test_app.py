"""Unit tests for rigtop.app — TxWatchdog, resolve_position, collect_meters."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from rigtop.app import TxWatchdog, collect_meters, resolve_position
from rigtop.config import WatchdogConfig
from rigtop.sources import Position


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rig(pos=None, freq=145_500_000, mode="FM", ptt=False, strength=None):
    """Minimal RigctldSource mock."""
    rig = MagicMock()
    rig.get_position.return_value = pos
    rig.get_frequency.return_value = freq
    rig.get_mode_and_passband.return_value = (mode, 15000)
    rig.get_ptt.return_value = ptt
    rig.get_strength.return_value = strength
    rig.get_meters.return_value = {}
    rig.get_level.return_value = None
    return rig


def _gps(pos=None):
    gps = MagicMock()
    gps.get_position.return_value = pos
    return gps


# ---------------------------------------------------------------------------
# resolve_position
# ---------------------------------------------------------------------------

class TestResolvePosition:
    _pos = Position(lat=59.33, lon=18.07)
    _fallback_pos = Position(lat=60.0, lon=20.0)
    _static_pos = Position(lat=0.0, lon=0.0)

    def test_rig_position_used_first(self):
        rig = _rig(pos=self._pos)
        pos, src = resolve_position(rig, None, None)
        assert pos == self._pos
        assert src == "rig"

    def test_fallback_used_when_rig_has_no_fix(self):
        rig = _rig(pos=None)
        gps = _gps(pos=self._fallback_pos)
        pos, src = resolve_position(rig, gps, None)
        assert pos == self._fallback_pos
        assert src == "fallback"

    def test_static_used_when_both_missing(self):
        rig = _rig(pos=None)
        gps = _gps(pos=None)
        pos, src = resolve_position(rig, gps, self._static_pos)
        assert pos == self._static_pos
        assert src == "static"

    def test_returns_none_when_all_missing(self):
        rig = _rig(pos=None)
        pos, src = resolve_position(rig, None, None)
        assert pos is None
        assert src == "none"

    def test_fallback_not_called_when_rig_has_fix(self):
        rig = _rig(pos=self._pos)
        gps = _gps(pos=self._fallback_pos)
        resolve_position(rig, gps, None)
        gps.get_position.assert_not_called()

    def test_static_not_used_when_fallback_works(self):
        rig = _rig(pos=None)
        gps = _gps(pos=self._fallback_pos)
        pos, src = resolve_position(rig, gps, self._static_pos)
        assert src == "fallback"


# ---------------------------------------------------------------------------
# collect_meters
# ---------------------------------------------------------------------------

class TestCollectMeters:
    def test_strength_included(self):
        rig = _rig(strength=-10.0)
        m = collect_meters(rig)
        assert m["STRENGTH"] == pytest.approx(-10.0)

    def test_no_strength_skipped(self):
        rig = _rig(strength=None)
        m = collect_meters(rig)
        assert "STRENGTH" not in m

    def test_rfpower_included_when_present(self):
        rig = _rig()
        rig.get_level.return_value = 0.75
        m = collect_meters(rig)
        assert m["RFPOWER"] == pytest.approx(0.75)

    def test_rfpower_skipped_when_none(self):
        rig = _rig()
        rig.get_level.return_value = None
        m = collect_meters(rig)
        assert "RFPOWER" not in m

    def test_get_meters_values_merged(self):
        rig = _rig()
        rig.get_meters.return_value = {"SWR": 1.5, "ALC": 0.3}
        m = collect_meters(rig)
        assert m["SWR"] == pytest.approx(1.5)
        assert m["ALC"] == pytest.approx(0.3)

    def test_returns_empty_dict_when_nothing_available(self):
        rig = _rig(strength=None)
        m = collect_meters(rig)
        assert isinstance(m, dict)


# ---------------------------------------------------------------------------
# TxWatchdog
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


def _ptt_rig(readback=(False,), set_ok=True):
    """Rig whose get_ptt() yields *readback* in order (last value repeats)."""
    rig = MagicMock()
    seq = list(readback)
    rig.get_ptt.side_effect = lambda: seq.pop(0) if len(seq) > 1 else seq[0]
    rig.set_ptt.return_value = set_ok
    return rig


class TestTxWatchdog:
    def _wd(self, timeout=30):
        self.clock = FakeClock()
        return TxWatchdog(WatchdogConfig(tx_timeout=timeout), clock=self.clock)

    def test_not_tripped_initially(self):
        wd = self._wd()
        assert not wd.tripped
        assert wd.state == "UNKNOWN"

    def test_no_trip_within_timeout(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig()
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 10.0
        wd.update(True, rig, extras, None)
        assert not wd.tripped
        assert wd.state == "TX"
        rig.set_ptt.assert_not_called()

    def test_sustained_tx_releases_and_verifies_readback(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(False,))
        extras: dict = {"ptt": True}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        rig.set_ptt.assert_called_once_with(False)
        rig.get_ptt.assert_called()  # release was verified, not assumed
        assert wd.tripped
        assert not wd.release_failed
        assert extras["ptt"] is False
        assert extras["wd_tripped"] is True
        assert extras["wd_event"] == "released"

    def test_rejected_release_is_not_reported_as_released(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(True,), set_ok=False)  # rig rejects and stays in TX
        extras: dict = {"ptt": True}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert not wd.tripped
        assert wd.release_failed
        assert extras["ptt"] is True  # still transmitting — do not claim otherwise
        assert extras["wd_release_failed"] is True
        assert extras["wd_event"] == "release_failed"

    def test_accepted_release_but_readback_still_tx_is_a_failure(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(True,), set_ok=True)
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert wd.release_failed and not wd.tripped

    def test_readback_unavailable_is_a_failure(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(None,))
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert wd.release_failed and not wd.tripped

    def test_io_error_during_release_is_a_failure_not_an_exception(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig()
        rig.set_ptt.side_effect = ConnectionError("down")
        rig.get_ptt.side_effect = ConnectionError("down")
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert wd.release_failed

    def test_failed_release_is_retried_and_alerted_once(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(True, False), set_ok=True)
        tui = MagicMock()
        extras: dict = {}
        wd.update(True, rig, extras, tui)
        self.clock.t = 60.0
        wd.update(True, rig, extras, tui)  # attempt 1 fails
        self.clock.t = 62.0
        extras2: dict = {}
        wd.update(True, rig, extras2, tui)  # attempt 2 succeeds
        assert rig.set_ptt.call_count == 2
        assert wd.tripped and not wd.release_failed
        assert extras2["wd_event"] == "released"
        tui.show_watchdog_alert.assert_called()

    def test_failure_alert_not_repeated_while_failing(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(True,))
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert extras["wd_event"] == "release_failed"
        extras2: dict = {}
        self.clock.t = 62.0
        wd.update(True, rig, extras2, None)
        assert extras2["wd_event"] is None
        assert extras2["wd_release_failed"] is True
        assert rig.set_ptt.call_count == 2  # still retrying

    def test_rx_resets_everything(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(True,))
        extras: dict = {}
        wd.update(True, rig, extras, None)
        self.clock.t = 60.0
        wd.update(True, rig, extras, None)
        assert wd.release_failed
        self.clock.t = 61.0
        wd.update(False, rig, extras, None)
        assert wd.state == "RX"
        assert not wd.tripped and not wd.release_failed
        assert extras["wd_release_failed"] is False

    def test_unknown_state_during_tx_keeps_clock_and_still_trips(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig(readback=(False,))
        extras: dict = {}
        wd.update(True, rig, extras, None)  # TX seen at t=0
        self.clock.t = 20.0
        wd.update(None, rig, extras, None)  # comms lost — must not reset the clock
        assert wd.state == "UNKNOWN"
        rig.set_ptt.assert_not_called()
        self.clock.t = 40.0
        wd.update(None, rig, extras, None)
        rig.set_ptt.assert_called_once_with(False)
        assert wd.tripped

    def test_unknown_state_without_prior_tx_does_nothing(self):
        wd = self._wd(timeout=30)
        rig = _ptt_rig()
        self.clock.t = 1000.0
        wd.update(None, rig, {}, None)
        rig.set_ptt.assert_not_called()
        assert wd.state == "UNKNOWN"

    def test_no_config_never_trips(self):
        wd = TxWatchdog(None, clock=FakeClock(9999.0))
        rig = _ptt_rig()
        wd.update(True, rig, {}, None)
        assert not wd.tripped
        rig.set_ptt.assert_not_called()

    def test_tui_sink_alert_called_on_trip(self):
        wd = self._wd(timeout=10)
        rig = _ptt_rig()
        tui = MagicMock()
        wd.update(True, rig, {}, tui)
        self.clock.t = 20.0
        wd.update(True, rig, {}, tui)
        tui.show_watchdog_alert.assert_called_once()

    def test_second_trip_not_repeated_while_released(self):
        wd = self._wd(timeout=10)
        rig = _ptt_rig()
        wd.update(True, rig, {}, None)
        self.clock.t = 20.0
        wd.update(True, rig, {}, None)
        assert rig.set_ptt.call_count == 1
        self.clock.t = 30.0
        wd.update(False, rig, {}, None)
        assert not wd.tripped

    def test_reasserted_tx_after_release_is_released_again(self):
        wd = self._wd(timeout=10)
        rig = _ptt_rig()
        wd.update(True, rig, {}, None)
        self.clock.t = 20.0
        wd.update(True, rig, {}, None)
        self.clock.t = 22.0
        wd.update(True, rig, {}, None)  # rig is transmitting again
        assert rig.set_ptt.call_count == 2

    def test_rig_none_counts_as_failed_release(self):
        wd = self._wd(timeout=10)
        wd.update(True, None, {}, None)
        self.clock.t = 20.0
        wd.update(True, None, {}, None)
        assert wd.release_failed


# ---------------------------------------------------------------------------
# _print_cycle
# ---------------------------------------------------------------------------


class TestPrintCycle:
    _pos = Position(lat=59.33, lon=18.07)

    def test_prints_zones_when_location_present(self, capsys):
        from rigtop.app import _print_cycle
        location = {"cq": "18", "iaru": "18", "cc": "SE", "country": "Sweden"}
        _print_cycle("12:00:00", self._pos, "JP90qd", {"gps_src": "rig", "location": location})
        out = capsys.readouterr().out
        assert "CQ 18" in out
        assert "ITU 18" in out

    def test_no_zones_printed_when_location_missing(self, capsys):
        from rigtop.app import _print_cycle
        _print_cycle("12:00:00", self._pos, "JP90qd", {"gps_src": "static"})
        out = capsys.readouterr().out
        assert "CQ" not in out
        assert "ITU" not in out

    def test_no_output_when_no_fix(self, capsys):
        from rigtop.app import _print_cycle
        _print_cycle("12:00:00", None, "", {})
        out = capsys.readouterr().out
        assert "No GPS fix" in out


# ---------------------------------------------------------------------------
# TUI poll path uses the shared watchdog on raw PTT (not the display hold)
# ---------------------------------------------------------------------------


class TestTuiPollWatchdog:
    def _app(self, rig, clock):
        from rigtop.sinks.tui import RigtopApp

        app = RigtopApp(rig=rig, sinks=[], meters=False, watchdog=WatchdogConfig(tx_timeout=10))
        app._wd = TxWatchdog(WatchdogConfig(tx_timeout=10), clock=clock)
        return app

    def _rig(self, ptt_reads, set_ok=True):
        rig = MagicMock()
        rig.get_position.return_value = None
        rig.get_frequency.return_value = "145500000"
        rig.get_mode_and_passband.return_value = ("FM", 0)
        reads = list(ptt_reads)
        rig.get_ptt.side_effect = lambda: reads.pop(0) if len(reads) > 1 else reads[0]
        rig.set_ptt.return_value = set_ok
        return rig

    def test_verified_release_reported_in_poll_result(self):
        clock = FakeClock()
        # poll 1: TX; poll 2 (t=20): TX → release; readback RX
        rig = self._rig([True, True, False])
        app = self._app(rig, clock)
        first = app._do_poll()
        assert first["ptt"] is True and first["wd_event"] is None
        clock.t = 20.0
        second = app._do_poll()
        rig.set_ptt.assert_called_once_with(False)
        assert second["ptt"] is False
        assert second["wd_tripped"] is True
        assert second["wd_event"] == "released"

    def test_unconfirmed_release_keeps_tx_visible(self):
        clock = FakeClock()
        rig = self._rig([True], set_ok=False)
        app = self._app(rig, clock)
        app._do_poll()
        clock.t = 20.0
        res = app._do_poll()
        assert res["ptt"] is True
        assert res["wd_release_failed"] is True
        assert res["wd_event"] == "release_failed"

    def test_comms_loss_keeps_clock_and_reports_via_ui(self):
        clock = FakeClock()
        rig = self._rig([True])
        app = self._app(rig, clock)
        app._do_poll()  # TX seen at t=0
        rig.get_ptt.side_effect = ConnectionError("down")
        app.call_from_thread = MagicMock()
        clock.t = 20.0
        with pytest.raises(ConnectionError):
            app._do_poll()
        # Watchdog tried to release and could not confirm; UI was told.
        assert app._wd.release_failed
        sent = app.call_from_thread.call_args.args[1]
        assert sent["wd_event"] == "release_failed"
