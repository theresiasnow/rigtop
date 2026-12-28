"""The satellite service with Direwolf, and :sat in the TUI (no network, no rig, no modem)."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from rigtop.config import SatChannelConfig, SatellitesConfig
from rigtop.sat_service import SatRow, SatService, SatView
from rigtop.sat_tracker import TrackState
from rigtop.satellites import Look, Pass
from rigtop.sinks.sat_panel import SatPanel, render_view
from rigtop.sinks.tui import PropagationPanel, RigtopApp
from rigtop.sources import Position

T0 = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
HERE = Position(lat=59.33, lon=18.07)
ISS = 25544


class Orbit:
    epoch = T0 - timedelta(days=1)

    def look(self, observer, when):
        s = (when - T0).total_seconds()
        return Look(az=214, el=38 if 10 <= s <= 610 else -10, range_km=900, range_rate=-4)


class Store:
    error = ""

    def __init__(self, *norads):
        self.norads = norads

    def get(self, norad):
        return Orbit() if norad in self.norads else None

    def refresh(self):
        return 3600.0


class Launcher:
    """Records what Direwolf would have been told."""

    def __init__(self, tmp_path, *, running, profile=None, has_aprs=True, start_error=None):
        self.running = running
        self.active_config = profile
        self.stderr_callback = None
        self.calls = []
        self.receive_only = False
        self._start_error = start_error
        self._conf = tmp_path / "direwolf-aprs.conf"
        if has_aprs:
            self._conf.write_text("MODEM 1200\n", encoding="utf-8")

    def source_config(self, profile):
        return self._conf

    def switch_config(self, profile, beacon_enabled=True, *, receive_only=False):
        self.calls.append(("switch", profile, beacon_enabled, receive_only))
        self.active_config, self.receive_only = profile, receive_only

    def start(self):
        if self._start_error:
            raise self._start_error
        self.calls.append(("start",))
        self.running = True

    def stop(self):
        self.calls.append(("stop",))
        self.running = False


def make_rig():
    rig = MagicMock()
    rig.freq, rig.mode = 144_800_000, "PKTFM"
    rig.get_ptt.return_value = False
    rig.get_frequency.side_effect = lambda: str(rig.freq)
    rig.get_mode.side_effect = lambda: rig.mode
    rig.set_freq.side_effect = lambda hz: setattr(rig, "freq", hz) or True
    rig.set_mode.side_effect = lambda m, *a: setattr(rig, "mode", m) or True
    return rig


def make_service(launcher=None, **kw):
    events, views = [], []
    service = SatService(
        SatellitesConfig(),
        make_rig(),
        launcher=launcher,
        on_view=views.append,
        on_event=lambda severity, text: events.append(text),
        alive=lambda: True,
        store=Store(ISS),
        **kw,
    )
    service.position = HERE
    return service, events, views


def run_pass(service, channel, *seconds):
    service.step(T0, command=service.find("ISS", channel), has_command=True)
    for s in seconds:
        service.step(T0 + timedelta(seconds=s))


class TestModem:
    def test_running_direwolf_is_receive_only_until_the_rig_is_back(self, tmp_path):
        lnchr = Launcher(tmp_path, running=True, profile="packet")
        service, _, _ = make_service(lnchr, beacon_enabled=lambda: False)
        run_pass(service, "voice", 20)
        assert service.holds_modem
        assert lnchr.calls == [("switch", "packet", True, True)]
        service.step(T0 + timedelta(seconds=620))
        assert not service.holds_modem
        assert lnchr.calls[1:] == [("switch", "packet", False, False)]  # beacon choice kept

    def test_packet_channel_starts_and_stops_direwolf(self, tmp_path):
        lnchr = Launcher(tmp_path, running=False)
        service, _, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        assert lnchr.calls == [("switch", "aprs", True, True), ("start",)]
        service.step(T0 + timedelta(seconds=620))
        assert lnchr.calls[2:] == [("stop",)]

    def test_voice_channel_does_not_start_direwolf(self, tmp_path):
        lnchr = Launcher(tmp_path, running=False)
        service, _, _ = make_service(lnchr)
        run_pass(service, "voice", 20, 620)
        assert lnchr.calls == []

    def test_changing_channel_remembers_the_first_modem_state(self, tmp_path):
        lnchr = Launcher(tmp_path, running=True, profile="packet")
        service, _, _ = make_service(lnchr)
        run_pass(service, "voice", 20)
        run_pass(service, "aprs", 21, 620)
        assert lnchr.calls[-1] == ("switch", "packet", True, False)

    def test_listens_without_decoding_when_direwolf_cannot_start(self, tmp_path):
        lnchr = Launcher(tmp_path, running=False, start_error=RuntimeError("no sound card"))
        service, events, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        assert service.state is TrackState.TRACKING
        assert any("no sound card" in e for e in events)

    def test_does_not_tune_if_direwolf_keeps_running_unsilenced(self, tmp_path):
        lnchr = Launcher(tmp_path, running=True, profile="aprs")
        lnchr.switch_config = MagicMock(side_effect=[RuntimeError("stuck"), None])
        service, _, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        assert service.state is TrackState.IDLE
        service._tracker._rig.set_freq.assert_not_called()

    def test_tuned_by_hand_leaves_direwolf_receive_only(self, tmp_path):
        lnchr = Launcher(tmp_path, running=True, profile="aprs")
        service, events, _ = make_service(lnchr)
        run_pass(service, "aprs", 20)
        service._tracker._rig.freq = 433_500_000
        service.step(T0 + timedelta(seconds=21))
        assert lnchr.receive_only
        assert any("receive only" in e for e in events)


class TestView:
    def test_rig_errors_do_not_stop_the_panel(self):
        service, _, views = make_service()
        service.visible = True
        run_pass(service, "voice", 20)
        service._tracker._rig.get_ptt.side_effect = TimeoutError
        service.step(T0 + timedelta(seconds=30))
        assert views[-1].note == "rig does not answer"

    def test_panel_text(self):
        service, _, views = make_service()
        service.visible = True
        run_pass(service, "aprs", 20)
        text = render_view(views[-1]).plain
        assert "TRACKING ISS aprs  437.825 FM  Doppler +5.8 kHz" in text
        assert "▲ ISS" in text
        assert "az 214° SW  el 38°" in text
        assert "LOS in 9:5" in text
        assert "SO-50   no orbit data" in text

    def test_next_pass_and_no_position(self):
        p = Pass(T0 + timedelta(minutes=47), T0 + timedelta(minutes=57), 61.2, 315)
        row = SatRow("SO-50", Look(0, -20, 9000, 1), p)
        text = render_view(SatView(T0, [row])).plain
        assert "SO-50   in 47 min" in text
        assert "max 61°  rises NW" in text
        service, _, _ = make_service()
        service.position = None
        assert service.view(T0).problem == "No position yet"

    def test_a_long_wait_does_not_run_into_the_clock(self):
        p = Pass(T0 + timedelta(hours=10, minutes=3), T0 + timedelta(hours=10, minutes=9), 25, 180)
        text = render_view(SatView(T0, [SatRow("SO-50", Look(0, -20, 9000, 1), p)])).plain
        assert f"in 10h 03m {p.aos.astimezone():%H:%M}" in text

    def test_old_orbits_are_flagged(self, monkeypatch):
        service, _, _ = make_service()
        assert service.view(T0).problem == ""
        monkeypatch.setattr(Orbit, "epoch", T0 - timedelta(days=12))
        assert "12 days old" in service.view(T0).problem


@pytest.fixture
def quiet_app(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)
    monkeypatch.setattr(SatService, "start", lambda self: None)


def in_app(check, **kw):
    async def go():
        app = RigtopApp(rig=kw.pop("rig", make_rig()), sinks=[], **kw)
        async with app.run_test(size=(120, 40)) as pilot:
            app.notify = MagicMock()
            await check(app, pilot)

    asyncio.run(go())


class TestCommand:
    def test_toggles_with_the_propagation_panel(self, quiet_app):
        async def check(app, pilot):
            sat, prop = app.query_one(SatPanel), app.query_one(PropagationPanel)
            assert (sat.display, prop.display) == (False, True)
            app.execute_command(":sat")
            await pilot.pause()
            assert (sat.display, prop.display) == (True, False)
            assert sat.size.height == 6
            app.execute_command("sat")
            assert (sat.display, prop.display) == (False, True)

        in_app(check)

    def test_shown_at_startup_when_configured(self, quiet_app):
        async def check(app, pilot):
            assert app.query_one(SatPanel).display

        in_app(check, satellites=SatellitesConfig(show=True))

    def test_nothing_is_started_until_asked_for(self, quiet_app, monkeypatch):
        started = MagicMock()
        monkeypatch.setattr(SatService, "start", started)

        async def check(app, pilot):
            started.assert_not_called()
            app.execute_command("sat iss")
            started.assert_called()

        in_app(check)

    def test_track_and_off_reach_the_service(self, quiet_app):
        async def check(app, pilot):
            app.execute_command("sat iss voice")
            assert app._sat._commands.get_nowait().freq == 437.8
            app.execute_command("sat off")
            assert app._sat._commands.get_nowait() is None

        in_app(check)

    def test_unknown_names_list_what_exists(self, quiet_app):
        async def check(app, pilot):
            app.execute_command("sat mir")
            assert "SO-50" in app.notify.call_args.args[0]
            app.execute_command("sat iss nope")
            assert "voice" in app.notify.call_args.args[0]
            assert app._sat._commands.empty()

        in_app(check)

    def test_without_cat_only_shows_the_panel(self, quiet_app):
        async def check(app, pilot):
            app.execute_command("sat iss")
            assert app._sat._commands.empty()
            assert "437.825" in app.notify.call_args.args[0]

        in_app(check, rig=None)

    @pytest.mark.parametrize("command", ["aprs on", "packet on", "dw aprs", "freq 145.5"])
    def test_commands_that_would_transmit_or_retune_are_held(self, quiet_app, command):
        async def check(app, pilot):
            app._sat._modem = (False, None)
            app.execute_command(command)
            assert ":sat off first" in app.notify.call_args.args[0]
            app._rig.set_freq.assert_not_called()

        in_app(check)

    def test_beacon_on_waits_for_the_end_of_the_pass(self, quiet_app, tmp_path):
        lnchr = Launcher(tmp_path, running=True, profile="aprs")

        async def check(app, pilot):
            app._sat._modem = (True, "aprs")
            before = threading.active_count()
            app.execute_command("beacon on")
            assert threading.active_count() == before
            assert lnchr.calls == []

        in_app(check, dw_launcher=lnchr)

    def test_the_whole_way_with_the_real_thread(self, monkeypatch):
        for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)

        class AlwaysUp(Orbit):
            epoch = datetime.now(UTC)

            def look(self, observer, when):
                return Look(214, 38, 900, -4)

        async def check(app, pilot):
            app._sat._store = Store(ISS)
            app._sat._store.get = lambda norad: AlwaysUp()
            app._sat.position = HERE
            app.execute_command("sat iss")
            for _ in range(100):
                await asyncio.sleep(0.05)
                if app._rig.mode == "FM" and "SAT" in app.sub_title:
                    break
            assert app._rig.freq == 437_830_840
            assert "SAT" in app.sub_title
            app.execute_command("sat off")
            for _ in range(100):
                await asyncio.sleep(0.05)
                if app._rig.freq == 144_800_000 and app._sat.state is TrackState.IDLE:
                    break
            assert (app._rig.freq, app._rig.mode) == (144_800_000, "PKTFM")

        in_app(check)


def test_bad_channel_config():
    with pytest.raises(ValueError):
        SatChannelConfig(sat="two words", norad=1, freq=145)
