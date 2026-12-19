"""Unit tests for rigtop.app — TxWatchdog, resolve_position, collect_meters, console loop."""

from __future__ import annotations

import inspect
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import rigtop.app as app_module
from rigtop.app import TxWatchdog, _report_watchdog, collect_meters, resolve_position
from rigtop.config import WatchdogConfig
from rigtop.sources import Position
from rigtop.watchdog import REKEY_ALERT_AT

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


class FakeClock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRig:
    """rigctld fake that models Hamlib's PTT cache.

    Hamlib caches PTT for ~1 s and ``rig_set_ptt`` writes the *commanded* value into that
    cache.  So until the cache expires (``sleep()`` models time passing) ``get_ptt()``
    echoes the last command, whatever the radio is really doing.  Afterwards it reports
    the radio itself (``keyed``).

    keyed:      what the radio is really doing (True = transmitting)
    obeys:      whether the radio follows a successful set_ptt
    set_ok:     False -> set_ptt is rejected (returns False, nothing changes)
    unreadable: get_ptt() returns None
    io_error:   every PTT call raises ConnectionError (link down)
    """

    host = "127.0.0.1"
    port = 4532

    def __init__(
        self,
        *,
        keyed=False,
        obeys=True,
        set_ok=True,
        unreadable=False,
        io_error=False,
        pos=None,
    ):
        self.keyed = keyed
        self.obeys = obeys
        self.set_ok = set_ok
        self.unreadable = unreadable
        self.io_error = io_error
        self.position = pos
        self.calls: list[tuple] = []
        self._cache: bool | None = None  # None = cache expired

    def __str__(self):
        return "FakeRig"

    # -- PTT -------------------------------------------------------------
    def set_ptt(self, on):
        self.calls.append(("set_ptt", on))
        if self.io_error:
            raise ConnectionError  # link down
        if not self.set_ok:
            return False
        self._cache = on
        if self.obeys:
            self.keyed = on
        return True

    def get_ptt(self):
        self.calls.append(("get_ptt",))
        if self.io_error:
            raise ConnectionError  # link down
        if self.unreadable:
            return None
        return self._cache if self._cache is not None else self.keyed

    def sleep(self, seconds):
        """Injected as the watchdog's sleep: time passes, the Hamlib cache expires."""
        self.calls.append(("sleep", seconds))
        self._cache = None

    # -- everything else the poll loops read ----------------------------
    def get_position(self):
        return self.position

    def get_frequency(self):
        return "145500000"

    def get_mode_and_passband(self):
        return ("FM", 0)

    def get_strength(self):
        return None

    def get_meters(self, levels=None):
        return {}

    def get_level(self, name):
        return None

    def get_func(self, name):
        return None

    def reconnect(self):
        self.calls.append(("reconnect",))

    # -- helpers ----------------------------------------------------------
    def names(self):
        return [c[0] for c in self.calls]

    def release_requests(self):
        return self.calls.count(("set_ptt", False))


def _make(timeout=30, verify_delay=0.5, **rig_kw):
    """Watchdog + fake rig + clock; the watchdog's sleep expires the rig's PTT cache."""
    clock = FakeClock()
    rig = FakeRig(**rig_kw)
    wd = TxWatchdog(
        WatchdogConfig(tx_timeout=timeout), clock=clock, sleep=rig.sleep, verify_delay=verify_delay
    )
    return wd, rig, clock


def _step(wd, rig, clock, t, ptt):
    """Feed one observation at time *t*; returns the extras dict the watchdog filled."""
    clock.t = t
    extras: dict = {"ptt": ptt}
    wd.update(ptt, rig, extras)
    return extras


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
        _, src = resolve_position(rig, gps, self._static_pos)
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

    def test_slow_strength_and_rfpower_are_skipped_not_fatal(self):
        rig = _rig()
        rig.get_strength.side_effect = TimeoutError("slow")
        rig.get_level.side_effect = TimeoutError("slow")
        rig.get_meters.return_value = {"SWR": 1.2}
        assert collect_meters(rig) == {"SWR": 1.2}

    def test_dead_link_still_propagates(self):
        rig = _rig()
        rig.get_strength.side_effect = ConnectionError("down")
        with pytest.raises(ConnectionError):
            collect_meters(rig)


# ---------------------------------------------------------------------------
# FakeRig sanity: the test double must actually model the Hamlib cache trap
# ---------------------------------------------------------------------------


class TestFakeRigModel:
    def test_readback_right_after_command_echoes_the_command(self):
        rig = FakeRig(keyed=True, obeys=False)
        rig.set_ptt(False)
        assert rig.get_ptt() is False  # stale cache: the radio is still keyed
        assert rig.keyed is True

    def test_readback_after_cache_expiry_reports_the_radio(self):
        rig = FakeRig(keyed=True, obeys=False)
        rig.set_ptt(False)
        rig.sleep(1.2)
        assert rig.get_ptt() is True


# ---------------------------------------------------------------------------
# TxWatchdog
# ---------------------------------------------------------------------------


class TestTxWatchdog:
    def test_not_tripped_initially(self):
        wd, _, _ = _make()
        assert not wd.tripped
        assert not wd.release_failed
        assert not wd.rekeying
        assert wd.state == "UNKNOWN"

    def test_no_trip_within_timeout(self):
        wd, rig, clock = _make(timeout=30, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 10.0, True)
        assert not wd.tripped
        assert wd.state == "TX"
        assert rig.release_requests() == 0

    def test_sustained_tx_releases_and_verifies_readback(self):
        wd, rig, clock = _make(timeout=30, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        extras = _step(wd, rig, clock, 60.0, True)
        assert rig.release_requests() == 1
        assert "get_ptt" in rig.names()  # release was verified, not assumed
        assert wd.tripped
        assert not wd.release_failed
        assert wd.state == "RX"
        assert extras["ptt"] is False
        assert extras["wd_tripped"] is True
        assert extras["wd_release_failed"] is False
        assert extras["wd_rekeying"] is False
        assert extras["wd_event"] == "released"

    # -- [6] the read-back must wait out Hamlib's PTT cache ---------------------------------

    def test_readback_happens_only_after_the_verify_delay(self):
        wd, rig, clock = _make(timeout=30, verify_delay=0.7, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 60.0, True)
        assert rig.names() == ["set_ptt", "sleep", "get_ptt"]
        assert rig.calls[1] == ("sleep", 0.7)

    def test_stale_cached_rx_is_not_mistaken_for_a_release(self):
        # The rig accepts the command (Hamlib caches the commanded RX) but the radio stays
        # keyed.  Read straight after the command it would look released; only the read
        # after the delay tells the truth.
        wd, rig, clock = _make(timeout=30, keyed=True, obeys=False)
        _step(wd, rig, clock, 0.0, True)
        extras = _step(wd, rig, clock, 60.0, True)
        assert "sleep" in rig.names()
        assert wd.release_failed
        assert not wd.tripped
        assert extras["ptt"] is True  # still transmitting — do not claim otherwise
        assert extras["wd_event"] == "release_failed"

    def test_radio_reading_rx_after_the_delay_is_a_verified_release(self):
        wd, rig, clock = _make(timeout=30, keyed=True, obeys=True)
        _step(wd, rig, clock, 0.0, True)
        extras = _step(wd, rig, clock, 60.0, True)
        assert wd.tripped and not wd.release_failed
        assert extras["wd_event"] == "released"
        assert rig.keyed is False

    def test_default_verify_delay_outlasts_hamlib_cache(self, monkeypatch):
        slept: list[float] = []
        monkeypatch.setattr(time, "sleep", slept.append)
        clock = FakeClock()
        rig = FakeRig(keyed=True)
        wd = TxWatchdog(WatchdogConfig(tx_timeout=30), clock=clock)  # real default sleep
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 60.0, True)
        assert len(slept) == 1
        assert slept[0] > 1.0  # Hamlib caches PTT for 1000 ms

    # -- failure modes ----------------------------------------------------------------------

    def test_rejected_release_is_not_reported_as_released(self):
        wd, rig, clock = _make(timeout=30, keyed=True, set_ok=False)
        _step(wd, rig, clock, 0.0, True)
        extras = _step(wd, rig, clock, 60.0, True)
        assert not wd.tripped
        assert wd.release_failed
        assert extras["ptt"] is True
        assert extras["wd_release_failed"] is True
        assert extras["wd_event"] == "release_failed"

    def test_readback_unavailable_is_a_failure(self):
        wd, rig, clock = _make(timeout=30, keyed=True, unreadable=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 60.0, True)
        assert wd.release_failed and not wd.tripped

    def test_io_error_during_release_is_a_failure_not_an_exception(self):
        wd, rig, clock = _make(timeout=30, keyed=True, io_error=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 60.0, True)  # must not raise
        assert rig.release_requests() == 1
        assert wd.release_failed and not wd.tripped

    def test_rig_none_counts_as_failed_release(self):
        clock = FakeClock()
        wd = TxWatchdog(WatchdogConfig(tx_timeout=10), clock=clock, sleep=lambda s: None)
        _step(wd, None, clock, 0.0, True)
        _step(wd, None, clock, 20.0, True)
        assert wd.release_failed

    def test_failed_release_is_retried_and_alerted_once(self):
        wd, rig, clock = _make(timeout=30, keyed=True, obeys=False)
        events = [_step(wd, rig, clock, 0.0, True)["wd_event"]]
        events.append(_step(wd, rig, clock, 60.0, True)["wd_event"])  # attempt 1 fails
        rig.obeys = True  # the radio finally listens
        events.append(_step(wd, rig, clock, 62.0, True)["wd_event"])  # attempt 2 succeeds
        events.append(_step(wd, rig, clock, 64.0, None)["wd_event"])  # nothing new to report
        assert rig.release_requests() == 2
        assert wd.tripped and not wd.release_failed
        assert events == [None, "release_failed", "released", None]

    def test_failure_alert_not_repeated_while_failing(self):
        wd, rig, clock = _make(timeout=30, keyed=True, obeys=False)
        events = [_step(wd, rig, clock, 0.0, True)["wd_event"]]
        for t in (60.0, 62.0, 64.0, 66.0):
            extras = _step(wd, rig, clock, t, True)
            events.append(extras["wd_event"])
            assert extras["wd_release_failed"] is True  # still flagged every poll
        assert events == [None, "release_failed", None, None, None]
        assert rig.release_requests() == 4  # but still retrying on every poll

    def test_rx_resets_everything(self):
        wd, rig, clock = _make(timeout=30, keyed=True, obeys=False)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 60.0, True)
        assert wd.release_failed
        extras = _step(wd, rig, clock, 61.0, False)
        assert wd.state == "RX"
        assert not wd.tripped and not wd.release_failed and not wd.rekeying
        assert extras["wd_release_failed"] is False
        assert extras["wd_rekeying"] is False

    # -- UNKNOWN readings -------------------------------------------------------------------

    def test_unknown_state_during_tx_keeps_clock_and_still_trips(self):
        wd, rig, clock = _make(timeout=30, keyed=True)
        _step(wd, rig, clock, 0.0, True)  # TX seen at t=0
        _step(wd, rig, clock, 20.0, None)  # comms lost — must not reset the clock
        assert wd.state == "UNKNOWN"
        assert rig.release_requests() == 0
        _step(wd, rig, clock, 40.0, None)
        assert rig.release_requests() == 1
        assert wd.tripped

    def test_unknown_state_without_prior_tx_does_nothing(self):
        wd, rig, clock = _make(timeout=30)
        _step(wd, rig, clock, 1000.0, None)
        assert rig.release_requests() == 0
        assert wd.state == "UNKNOWN"

    def test_no_config_never_trips(self):
        clock = FakeClock(9999.0)
        rig = FakeRig(keyed=True)
        wd = TxWatchdog(None, clock=clock, sleep=rig.sleep)
        wd.update(True, rig, {})
        assert not wd.tripped
        assert rig.release_requests() == 0

    def test_second_trip_not_repeated_while_released(self):
        wd, rig, clock = _make(timeout=10, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 20.0, True)
        assert rig.release_requests() == 1
        assert wd.tripped
        # PTT reading lost right after a verified release: that is not a TX in progress.
        for t in (30.0, 100.0, 1000.0):
            extras = _step(wd, rig, clock, t, None)
            assert extras["wd_event"] is None
            assert extras["wd_tripped"] is True
        assert rig.release_requests() == 1
        assert wd.tripped
        _step(wd, rig, clock, 1001.0, False)
        assert not wd.tripped
        assert wd.state == "RX"

    # -- [8] a re-keyed TX after a release is a NEW TX with a full window -------------------

    def test_next_tx_after_release_gets_a_full_window(self):
        wd, rig, clock = _make(timeout=10, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        released = _step(wd, rig, clock, 10.0, True)
        assert released["wd_event"] == "released"
        assert rig.release_requests() == 1

        rig.keyed = True  # key-up again, no RX poll in between
        extras = _step(wd, rig, clock, 12.0, True)
        assert extras["wd_event"] is None  # not cut off at once
        assert rig.release_requests() == 1
        assert not wd.tripped
        _step(wd, rig, clock, 21.9, True)  # 9.9 s into the new TX
        assert rig.release_requests() == 1
        again = _step(wd, rig, clock, 22.0, True)  # tx_timeout reached
        assert rig.release_requests() == 2
        assert again["wd_event"] == "released"
        assert again["ptt"] is False

    # -- [7] re-key escalation ---------------------------------------------------------------

    @staticmethod
    def _rekey_episode(wd, rig, clock, t0, timeout):
        """TX -> verified release -> key-up observed REKEY_ALERT_AT times, never an RX read.

        Returns (events, last extras, end time).
        """
        events: list = []
        extras: dict = {}

        def step(t):
            nonlocal extras
            extras = _step(wd, rig, clock, t, True)
            events.append(extras["wd_event"])

        t = t0
        step(t)
        t += timeout
        step(t)  # forced release
        for n in range(1, REKEY_ALERT_AT + 1):
            t += 2.0
            step(t)  # radio keyed up again
            if n < REKEY_ALERT_AT:
                t += timeout
                step(t)  # that TX also times out and is released
        return events, extras, t

    def test_repeated_rekeys_raise_rekeying_exactly_once(self):
        wd, rig, clock = _make(timeout=10, keyed=True)
        events, extras, t = self._rekey_episode(wd, rig, clock, 0.0, 10)
        assert events.count("released") == REKEY_ALERT_AT
        assert events[-1] == "rekeying"
        assert events.count("rekeying") == 1
        assert wd.rekeying
        assert extras["wd_rekeying"] is True

        # The episode goes on: more releases, more key-ups — but no second alert.
        more: list = []
        for _ in range(3):
            t += 10
            more.append(_step(wd, rig, clock, t, True)["wd_event"])  # released again
            t += 2
            ex = _step(wd, rig, clock, t, True)  # keyed up again
            more.append(ex["wd_event"])
            assert wd.rekeying
            assert ex["wd_rekeying"] is True
        assert "rekeying" not in more
        assert more.count("released") == 3

    def test_single_rekey_is_not_an_alert(self):
        assert REKEY_ALERT_AT >= 2  # one re-key must stay quiet; this guards the constant
        wd, rig, clock = _make(timeout=10, keyed=True)
        _step(wd, rig, clock, 0.0, True)
        _step(wd, rig, clock, 10.0, True)  # released
        extras = _step(wd, rig, clock, 12.0, True)  # first re-key
        assert extras["wd_event"] is None
        assert not wd.rekeying
        assert extras["wd_rekeying"] is False

    def test_update_false_clears_rekeying_and_starts_a_new_episode(self):
        wd, rig, clock = _make(timeout=10, keyed=True)
        events, _, t = self._rekey_episode(wd, rig, clock, 0.0, 10)
        assert wd.rekeying and events[-1] == "rekeying"
        extras = _step(wd, rig, clock, t + 1, False)
        assert not wd.rekeying
        assert not wd.tripped and not wd.release_failed
        assert extras["wd_rekeying"] is False
        # The counter restarted: a new episode alerts again, again exactly once.
        events2, _, _ = self._rekey_episode(wd, rig, clock, t + 5, 10)
        assert events2.count("rekeying") == 1
        assert wd.rekeying

    def test_rx_between_releases_is_never_rekeying(self):
        wd, rig, clock = _make(timeout=10, keyed=True)
        t = 0.0
        events: list = []
        for _ in range(REKEY_ALERT_AT + 2):
            events.append(_step(wd, rig, clock, t, True)["wd_event"])
            t += 10
            events.append(_step(wd, rig, clock, t, True)["wd_event"])  # released
            t += 1
            _step(wd, rig, clock, t, False)  # the radio is seen in RX
            t += 1
            assert not wd.rekeying
        assert "rekeying" not in events
        assert events.count("released") == REKEY_ALERT_AT + 2

    # -- API contract -----------------------------------------------------------------------

    def test_update_has_no_tui_sink_parameter(self):
        assert "tui_sink" not in inspect.signature(TxWatchdog.update).parameters

    def test_app_reexports_the_watchdog_class(self):
        from rigtop.watchdog import TxWatchdog as Canonical

        assert TxWatchdog is Canonical

    def test_watchdog_module_does_not_import_app_or_sinks(self):
        code = (
            "import sys, rigtop.watchdog; "
            "bad = [m for m in ('rigtop.app', 'rigtop.sinks') if m in sys.modules]; "
            "sys.exit(1 if bad else 0)"
        )
        root = Path(__file__).resolve().parent.parent
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=root, capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, proc.stderr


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
# Console loop: _report_watchdog and run()
# ---------------------------------------------------------------------------


class TestReportWatchdog:
    def test_released(self, capsys):
        _report_watchdog({"wd_event": "released"}, has_tui=False)
        out = capsys.readouterr().out
        assert "TX WATCHDOG" in out
        assert "forced OFF" in out

    def test_release_failed(self, capsys):
        _report_watchdog({"wd_event": "release_failed"}, has_tui=False)
        out = capsys.readouterr().out
        assert "TX WATCHDOG" in out
        assert "NOT confirmed" in out

    def test_rekeying(self, capsys):
        _report_watchdog({"wd_event": "rekeying"}, has_tui=False)
        out = capsys.readouterr().out
        assert "TX WATCHDOG" in out
        assert "re-keying" in out
        assert "NOT confirmed" not in out

    def test_no_event_prints_nothing(self, capsys):
        _report_watchdog({"wd_event": None}, has_tui=False)
        _report_watchdog({}, has_tui=False)
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("event", ["released", "release_failed", "rekeying"])
    def test_tui_prints_nothing(self, capsys, event):
        _report_watchdog({"wd_event": event}, has_tui=True)
        assert capsys.readouterr().out == ""


class _LoopRig(FakeRig):
    """FakeRig that ends run() deterministically: the first PTT read at/after *stop_at*
    raises KeyboardInterrupt (which run() turns into a clean exit)."""

    def __init__(self, clock, stop_at, **kw):
        super().__init__(**kw)
        self._clock = clock
        self._stop_at = stop_at

    def get_ptt(self):
        if self._clock() >= self._stop_at:
            raise KeyboardInterrupt
        return super().get_ptt()


class _RecordingSink:
    tui = False

    def __init__(self):
        self.sent: list = []

    def __str__(self):
        return "RecordingSink"

    def send(self, pos, grid, **extras):
        self.sent.append((pos, grid, extras))


class TestConsoleLoopWatchdog:
    def _run(self, monkeypatch, rig, clock, sinks, *, timeout=10, interval=2.0):
        def fake_sleep(seconds):
            clock.t += seconds

        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        monkeypatch.setattr(
            app_module, "time", SimpleNamespace(sleep=fake_sleep, monotonic=clock)
        )
        monkeypatch.setattr(
            app_module,
            "TxWatchdog",
            lambda cfg: TxWatchdog(cfg, clock=clock, sleep=rig.sleep, verify_delay=0.5),
        )
        app_module.run(
            rig, sinks, interval=interval, watchdog=WatchdogConfig(tx_timeout=timeout)
        )

    def test_watchdog_runs_without_any_gps_position(self, monkeypatch, capsys):
        clock = FakeClock()
        rig = _LoopRig(clock, stop_at=40.0, keyed=True)  # no position from the rig
        sink = _RecordingSink()  # no gps_fallback, no static_pos either
        self._run(monkeypatch, rig, clock, [sink])

        assert sink.sent == []  # really positionless: sinks never got a send()
        out = capsys.readouterr().out
        assert "No GPS fix" in out
        assert rig.release_requests() == 1  # the watchdog released the stuck TX
        assert rig.keyed is False
        assert out.count("PTT forced OFF") == 1  # and the console said so, once

    def test_comms_loss_during_tx_is_reported_on_the_console(self, monkeypatch, capsys):
        clock = FakeClock()
        rig = _LoopRig(clock, stop_at=30.0, keyed=True)
        real_get_ptt = rig.get_ptt
        polled = []

        def get_ptt_then_lose_link():
            try:
                return real_get_ptt()
            finally:
                if not polled:  # the link drops right after the first successful poll
                    polled.append(True)
                    rig.io_error = True

        rig.get_ptt = get_ptt_then_lose_link
        self._run(monkeypatch, rig, clock, [], timeout=10)

        assert rig.release_requests() >= 1  # still tried to release with the link down
        out = capsys.readouterr().out
        assert "Connection error" in out
        assert out.count("NOT confirmed") == 1  # alerted once, not on every retry


# ---------------------------------------------------------------------------
# TUI poll path uses the shared watchdog on raw PTT (not the display hold)
# ---------------------------------------------------------------------------


def _tui_app(rig, clock, tx_timeout=10):
    from rigtop.sinks.tui import RigtopApp

    app = RigtopApp(
        rig=rig, sinks=[], meters=False, watchdog=WatchdogConfig(tx_timeout=tx_timeout)
    )
    app._wd = TxWatchdog(
        WatchdogConfig(tx_timeout=tx_timeout), clock=clock, sleep=rig.sleep, verify_delay=0.5
    )
    app.call_from_thread = MagicMock()
    return app


def _stub_widgets(app):
    """Replace query_one with per-selector mocks so _apply_data runs without a screen."""
    panels: dict = {}
    app.query_one = lambda sel, *_: panels.setdefault(sel, MagicMock())
    return panels


class TestTuiPollWatchdog:
    def test_verified_release_reported_in_poll_result(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True)
        app = _tui_app(rig, clock)
        first = app._do_poll()
        assert first["ptt"] is True and first["wd_event"] is None
        app.call_from_thread.assert_not_called()
        clock.t = 20.0
        second = app._do_poll()
        assert rig.release_requests() == 1
        assert second["ptt"] is False
        assert second["wd_tripped"] is True
        # The alert goes to the UI immediately; the result must not notify a second time.
        app.call_from_thread.assert_called_once()
        assert app.call_from_thread.call_args.args[0] == app._apply_wd_state
        assert app.call_from_thread.call_args.args[1]["wd_event"] == "released"
        assert second["wd_event"] is None

    def test_unconfirmed_release_keeps_tx_visible(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True, set_ok=False)
        app = _tui_app(rig, clock)
        app._do_poll()
        clock.t = 20.0
        res = app._do_poll()
        assert res["ptt"] is True
        assert res["wd_release_failed"] is True
        assert app.call_from_thread.call_args.args[1]["wd_event"] == "release_failed"
        assert res["wd_event"] is None

    def test_stale_cache_release_is_reported_as_failed_in_poll(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True, obeys=False)
        app = _tui_app(rig, clock)
        app._do_poll()
        clock.t = 20.0
        res = app._do_poll()
        assert res["ptt"] is True
        assert res["wd_release_failed"] is True
        assert res["wd_tripped"] is False

    def test_comms_loss_keeps_clock_and_reports_via_ui(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True)
        app = _tui_app(rig, clock)
        app._do_poll()  # TX seen at t=0
        rig.io_error = True
        clock.t = 20.0
        with pytest.raises(ConnectionError):
            app._do_poll()
        # Watchdog tried to release (with the link down) and could not confirm.
        assert rig.release_requests() == 1
        assert app._wd.release_failed
        app.call_from_thread.assert_called_once()
        assert app.call_from_thread.call_args.args[0] == app._apply_wd_state
        sent = app.call_from_thread.call_args.args[1]
        assert sent["wd_event"] == "release_failed"
        assert sent["wd_release_failed"] is True

    def test_alert_reaches_ui_even_if_a_later_read_in_the_same_poll_fails(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True, obeys=False)  # release will fail
        app = _tui_app(rig, clock)
        app._do_poll()  # TX at t=0
        rig.get_frequency = MagicMock(side_effect=ConnectionError("down"))
        clock.t = 20.0
        with pytest.raises(ConnectionError):
            app._do_poll()  # trips, release fails, THEN the link dies on get_frequency
        assert rig.release_requests() == 1
        app.call_from_thread.assert_called_once()
        assert app.call_from_thread.call_args.args[0] == app._apply_wd_state
        sent = app.call_from_thread.call_args.args[1]
        assert sent["wd_event"] == "release_failed"
        assert sent["wd_release_failed"] is True

    def test_released_poll_paints_rx_even_inside_the_display_hold(self):
        clock = FakeClock()
        rig = FakeRig(keyed=True)
        app = _tui_app(rig, clock)
        app.call_from_thread = lambda fn, *a: fn(*a)  # run UI callbacks inline
        app.notify = MagicMock()
        app._update_title = MagicMock()
        panels = _stub_widgets(app)
        from rigtop.sinks.tui import RigPanel

        app._apply_data(app._do_poll())  # TX seen: arms the 3 s display hold
        assert panels[RigPanel].render_data.call_args.args[3] is True
        clock.t = 20.0
        app._apply_data(app._do_poll())  # watchdog releases and verifies RX
        args = panels[RigPanel].render_data.call_args.args
        assert args[3] is False  # the hold must not paint the released radio as TX
        assert args[6] is True  # wd_tripped
        app.notify.assert_called_once()  # exactly one notification for the release

    # -- optional reads (timeouts must not discard the poll) --------------------------------

    def test_frequency_timeout_gives_freq_none_not_an_exception(self):
        rig = FakeRig()
        rig.get_frequency = MagicMock(side_effect=TimeoutError("slow"))
        app = _tui_app(rig, FakeClock())
        result = app._do_poll()
        assert result["freq"] is None
        assert result["mode"] == "FM"
        assert result["ptt"] is False

    def test_mode_timeout_gives_none_mode_and_passband(self):
        rig = FakeRig()
        rig.get_mode_and_passband = MagicMock(side_effect=TimeoutError("slow"))
        app = _tui_app(rig, FakeClock())
        result = app._do_poll()
        assert result["mode"] is None
        assert result["passband"] is None
        assert result["freq"] == "145500000"

    def test_no_position_gives_result_without_grid(self):
        rig = FakeRig(pos=None)
        app = _tui_app(rig, FakeClock())
        result = app._do_poll()
        assert result["pos"] is None
        assert "grid" not in result
        assert result["freq"] == "145500000"

    def test_meter_and_control_timeouts_do_not_discard_the_poll(self):
        rig = FakeRig()
        rig.get_strength = MagicMock(side_effect=TimeoutError("slow"))
        rig.get_level = MagicMock(side_effect=TimeoutError("slow"))
        rig.get_func = MagicMock(side_effect=TimeoutError("slow"))
        app = _tui_app(rig, FakeClock())
        app._meters_enabled = True
        app._ctrl_poll_n = 4  # this poll reads the controls too
        result = app._do_poll()
        assert result["meters"] == {}
        assert "controls" in result

    def test_dead_link_on_an_optional_read_still_aborts_the_poll(self):
        rig = FakeRig()
        rig.get_frequency = MagicMock(side_effect=ConnectionError("down"))
        app = _tui_app(rig, FakeClock())
        with pytest.raises(ConnectionError):
            app._do_poll()


class TestApplyWdState:
    @pytest.fixture
    def app(self):
        from rigtop.sinks.tui import RigtopApp

        app = RigtopApp(
            rig=FakeRig(), sinks=[], meters=False, watchdog=WatchdogConfig(tx_timeout=10)
        )
        app.notify = MagicMock()
        app._update_title = MagicMock()
        return app

    def test_release_failed_notifies_as_error_for_30s_and_sets_flag(self, app):
        app._apply_wd_state(
            {"wd_release_failed": True, "wd_event": "release_failed", "wd_tripped": False}
        )
        assert app._wd_release_failed is True
        app.notify.assert_called_once()
        kwargs = app.notify.call_args.kwargs
        assert kwargs["severity"] == "error"
        assert kwargs["timeout"] == 30
        assert "NOT confirmed" in app.notify.call_args.args[0]
        app._update_title.assert_called_once()

    def test_released_notifies_and_sets_tripped(self, app):
        app._apply_wd_state({"wd_tripped": True, "wd_event": "released"})
        assert app._wd_tripped is True
        assert app._wd_release_failed is False
        app.notify.assert_called_once()
        assert app.notify.call_args.kwargs["severity"] == "error"
        assert "forced OFF" in app.notify.call_args.args[0]
        app._update_title.assert_called_once()

    def test_released_clears_the_display_hold(self, app):
        app._tx_hold_until = time.monotonic() + 1000
        app._apply_wd_state({"wd_tripped": True, "wd_event": "released"})
        assert app._tx_hold_until == 0.0

    def test_rekeying_notifies_and_sets_flag(self, app):
        app._apply_wd_state({"wd_rekeying": True, "wd_event": "rekeying"})
        assert app._wd_rekeying is True
        app.notify.assert_called_once()
        kwargs = app.notify.call_args.kwargs
        assert kwargs["severity"] == "error"
        assert kwargs["timeout"] == 30
        assert "re-keying" in app.notify.call_args.args[0]
        app._update_title.assert_called_once()

    def test_flags_cleared_when_the_data_says_so(self, app):
        app._wd_tripped = True
        app._wd_release_failed = True
        app._wd_rekeying = True
        app._apply_wd_state(
            {"wd_tripped": False, "wd_release_failed": False, "wd_rekeying": False}
        )
        assert app._wd_tripped is False
        assert app._wd_release_failed is False
        assert app._wd_rekeying is False
        app._update_title.assert_called_once()
        app.notify.assert_not_called()

    def test_title_refreshed_only_when_a_flag_changes(self, app):
        app._apply_wd_state({})  # nothing set, nothing changed
        app._update_title.assert_not_called()
        data = {"wd_release_failed": True}
        app._apply_wd_state(data)
        assert app._update_title.call_count == 1
        app._apply_wd_state(data)  # same flags again (e.g. retries while failing)
        assert app._update_title.call_count == 1
        app._apply_wd_state({"wd_release_failed": True, "wd_rekeying": True})
        assert app._update_title.call_count == 2
        app.notify.assert_not_called()  # no event, no notification

    @pytest.mark.parametrize(
        ("failed", "rekeying", "tripped", "expected"),
        [
            (True, True, True, "⚠ PTT RELEASE FAILED"),
            (False, True, True, "⚠ RE-KEYING"),
            (False, False, True, "⚠ WATCHDOG"),
        ],
    )
    def test_title_badge_precedence(self, failed, rekeying, tripped, expected):
        from rigtop.sinks.tui import RigtopApp

        app = RigtopApp(
            rig=FakeRig(), sinks=[], meters=False, watchdog=WatchdogConfig(tx_timeout=10)
        )
        app._wd_release_failed = failed
        app._wd_rekeying = rekeying
        app._wd_tripped = tripped
        app._update_title()
        assert app.sub_title == expected

    def test_apply_data_released_event_zeroes_the_hold(self):
        from rigtop.sinks.tui import RigPanel, RigtopApp

        app = RigtopApp(
            rig=FakeRig(), sinks=[], meters=False, watchdog=WatchdogConfig(tx_timeout=10)
        )
        app.notify = MagicMock()
        app._update_title = MagicMock()
        panels = _stub_widgets(app)
        app._tx_hold_until = time.monotonic() + 1000  # hold still running
        # Without the event the hold repaints a fresh RX as TX ...
        app._apply_data({"ptt": False, "freq": "145500000"})
        assert panels[RigPanel].render_data.call_args.args[3] is True
        # ... but a verified release shows RX at once.
        app._apply_data(
            {"ptt": False, "freq": "145500000", "wd_tripped": True, "wd_event": "released"}
        )
        assert panels[RigPanel].render_data.call_args.args[3] is False
        assert app._tx_hold_until == 0.0
