"""Radios without CAT control (has_cat = false): the rig is None and nothing may touch it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import rigtop.app as app_module
from rigtop import cli
from rigtop.app import collect_meters, resolve_position
from rigtop.config import (
    AprsConfig,
    BbsConfig,
    Config,
    RigConfig,
    RigctldConfig,
    SinkConfig,
    load_config,
)
from rigtop.sinks.tui import (
    RigCommandPanel,
    RigControlPanel,
    RigPanel,
    RigtopApp,
)
from rigtop.sources import Position

STATIC = Position(lat=59.33, lon=18.07)
FALLBACK = Position(lat=60.0, lon=20.0)


def _cfg(*, has_cat: bool, rigctld: bool = False, aprs: bool = False) -> Config:
    return Config(
        rig=RigConfig(has_cat=has_cat),
        rigctld=RigctldConfig() if rigctld else None,
        aprs=AprsConfig(enabled=True, freq=144.8, qsy_mode="FM") if aprs else None,
    )


class _Boom:
    def __init__(self, *a, **k):
        raise AssertionError("must not be created for a rig without CAT")


class TestConfig:
    def test_defaults_to_cat(self):
        assert RigConfig().has_cat is True

    def test_loaded_from_toml(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text('[[rig]]\nname = "878"\nhas_cat = false\n', encoding="utf-8")
        cfg = load_config(f)
        assert cfg.rig.name == "878"
        assert cfg.rig.has_cat is False


class TestHelpers:
    def test_position_falls_back_without_a_rig(self):
        gps = SimpleNamespace(get_position=lambda: FALLBACK)
        assert resolve_position(None, gps, STATIC) == (FALLBACK, "fallback")
        assert resolve_position(None, None, STATIC) == (STATIC, "static")
        assert resolve_position(None, None, None) == (None, "none")

    def test_no_meters_without_a_rig(self):
        assert collect_meters(None) == {}


class _Sink:
    tui = False

    def __init__(self):
        self.sent: list = []

    def __str__(self):
        return "Sink"

    def send(self, pos, grid, **extras):
        self.sent.append((pos, grid, extras))


class TestConsoleLoop:
    def test_run_without_a_rig_sends_the_static_position(self, monkeypatch, capsys):
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        sink = _Sink()
        app_module.run(None, [sink], once=True, meters=True, static_pos=STATIC)
        assert len(sink.sent) == 1
        pos, grid, extras = sink.sent[0]
        assert pos == STATIC and grid
        assert extras["source_label"] == "no-rig"
        assert extras["freq"] is None and extras["mode"] is None
        assert extras["ptt"] is None
        assert extras["wd_tripped"] is False and extras["wd_release_failed"] is False
        assert "none (no CAT control)" in capsys.readouterr().out


def _app(**kw) -> RigtopApp:
    app = RigtopApp(rig=None, sinks=[], meters=True, **kw)
    app.call_from_thread = MagicMock()
    app.notify = MagicMock()
    return app


class TestTui:
    def test_poll_returns_position_only_and_never_reads_a_rig(self):
        app = _app(static_pos=STATIC)
        res = app._do_poll()
        assert res["pos"] == STATIC and res["gps_src"] == "static"
        assert res["source_label"] == "no-rig"
        assert res["grid"]
        assert not {"ptt", "freq", "mode", "meters", "controls"} & res.keys()
        app.call_from_thread.assert_not_called()

    def test_no_rig_and_no_position_source_says_none_not_rig(self):
        res = _app()._do_poll()
        assert res["pos"] is None and res["gps_src"] == "none"

    def test_poll_prefers_the_fallback_gps_over_static(self):
        gps = SimpleNamespace(
            connected=True, get_position=lambda: FALLBACK, reconnect=lambda **k: None
        )
        app = _app(static_pos=STATIC, gps_fallback=gps)
        assert app._do_poll()["gps_src"] == "fallback"

    def test_apply_data_skips_the_rig_panels_and_marks_the_rig_panel(self):
        app = _app(static_pos=STATIC)
        panels: dict = {}
        app.query_one = lambda sel, *_: panels.setdefault(sel, MagicMock())
        app._update_title = MagicMock()
        app._apply_data(app._do_poll())
        kwargs = panels[RigPanel].render_data.call_args.kwargs
        assert kwargs["has_cat"] is False
        assert RigControlPanel not in panels
        assert RigCommandPanel not in panels

    @pytest.mark.parametrize("has_rig", [False, True])
    def test_layout_mounts_the_rig_panels_only_with_a_rig(self, monkeypatch, has_rig):
        # Real (headless) Textual layout; the poll, connection and network workers are stubbed.
        for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)

        async def mounted() -> tuple[int, int, int]:
            rig = MagicMock() if has_rig else None
            app = RigtopApp(rig=rig, sinks=[], rig_config=RigConfig())
            async with app.run_test():
                return (
                    len(app.query(RigPanel)),
                    len(app.query(RigControlPanel)),
                    len(app.query(RigCommandPanel)),
                )

        rig_panel, control, command = asyncio.run(mounted())
        assert rig_panel == 1  # the status pane is always there
        assert (control, command) == ((1, 1) if has_rig else (0, 0))

    def test_with_a_rig_the_panels_are_still_updated(self):
        rig = MagicMock()
        app = RigtopApp(rig=rig, sinks=[], meters=False)
        app.call_from_thread = MagicMock()
        panels: dict = {}
        app.query_one = lambda sel, *_: panels.setdefault(sel, MagicMock())
        app._update_title = MagicMock()
        app._apply_data({"freq": "144800000", "mode": "FM", "ptt": False})
        assert panels[RigPanel].render_data.call_args.kwargs["has_cat"] is True
        assert RigControlPanel in panels and RigCommandPanel in panels

    @pytest.mark.parametrize(
        ("cmd", "args"),
        [
            ("_cmd_vol", []),
            ("_cmd_vol", ["50"]),
            ("_cmd_pwr", ["10"]),
            ("_cmd_att", []),
            ("_cmd_att", ["6"]),
            ("_cmd_pre", []),
            ("_cmd_pre", ["on"]),
            ("_cmd_freq", []),
            ("_cmd_freq", ["144.8"]),
            ("_cmd_mode", ["FM"]),
            ("_cmd_data", ["on"]),
        ],
    )
    def test_rig_commands_say_there_is_no_rig(self, cmd, args):
        app = _app()
        getattr(app, cmd)(args)
        app.notify.assert_called_once()
        assert app.notify.call_args.kwargs["severity"] == "error"
        assert "No rig" in app.notify.call_args.args[0]

    def test_rig_panel_says_there_is_no_cat_instead_of_ptt_or_frequency(self):
        panel = RigPanel()
        panel.update = MagicMock()
        panel.render_data(None, None, None, None, {}, "878UVii+", False, has_cat=False)
        text = panel.update.call_args.args[0].plain
        assert "878UVii+" in text and "No CAT control" in text
        assert "PTT" not in text and "RX" not in text


class TestCli:
    def test_connect_rig_returns_none_and_opens_no_socket(self, monkeypatch):
        monkeypatch.setattr(cli, "RigctldSource", _Boom)
        assert cli._connect_rig(_cfg(has_cat=False), None) is None

    def test_connect_rig_with_cat_still_connects(self, monkeypatch):
        made = []

        class Src:
            def __init__(self, host, port, ic705, civ_address):
                made.append((host, port, ic705, civ_address))

            def connect(self):
                pass

        monkeypatch.setattr(cli, "RigctldSource", Src)
        assert cli._connect_rig(_cfg(has_cat=True), None) is not None
        assert made == [("127.0.0.1", 4532, False, None)]

    def test_rigctld_is_not_started_without_cat_even_if_configured(self, monkeypatch):
        monkeypatch.setattr(cli, "RigctldLauncher", _Boom)
        assert cli._start_rigctld(_cfg(has_cat=False, rigctld=True)) == (None, None)

    def test_rigctld_is_started_with_cat_when_configured(self, monkeypatch):
        started = []

        class Launcher:
            def __init__(self, **kw):
                pass

            def start(self):
                started.append(True)

        monkeypatch.setattr(cli, "RigctldLauncher", Launcher)
        launcher, _buf = cli._start_rigctld(_cfg(has_cat=True, rigctld=True))
        assert launcher is not None and started == [True]

    def test_qsy_is_skipped_without_a_rig(self):
        cli._apply_qsy(_cfg(has_cat=False, aprs=True), None)  # must not raise

    @pytest.mark.parametrize("on_start", [True, False])
    def test_startup_tunes_the_rig_only_when_qsy_on_start(self, tmp_path, on_start):
        f = tmp_path / "rigtop.toml"
        f.write_text(
            '[aprs]\nenabled = true\nfreq = 144.8\nqsy_mode = "FM"\n'
            f"qsy_on_start = {str(on_start).lower()}\n",
            encoding="utf-8",
        )
        rig = MagicMock()
        cli._apply_qsy(load_config(f), rig)
        assert rig.set_freq.called is on_start
        assert rig.set_mode.called is on_start

    def test_shutdown_without_a_rig(self):
        cli._shutdown(cli.AppResources(rig=None))  # must not raise


class TestConsoleLoopErrors:
    """The except handler of app.run() with rig=None: reachable from any failing sink."""

    class _Sink:
        def __init__(self, tui: bool = False):
            self.tui = tui
            self.calls = 0
            self.alerts: list[tuple[str, str]] = []

        def __str__(self):
            return "Sink"

        def send(self, pos, grid, **extras):
            self.calls += 1
            if self.calls == 1:
                raise OSError("serial port vanished")
            raise KeyboardInterrupt  # ends run() cleanly on the second pass

        def show_alert(self, msg, where):
            self.alerts.append((msg, where))

    def _run(self, monkeypatch, sink):
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        monkeypatch.setattr(
            app_module, "time", SimpleNamespace(sleep=lambda s: None, monotonic=lambda: 0.0)
        )
        app_module.run(None, [sink], once=False, static_pos=STATIC)

    def test_a_failing_sink_without_a_rig_does_not_crash_the_loop(self, monkeypatch, capsys):
        sink = self._Sink()
        self._run(monkeypatch, sink)  # must not raise AttributeError on rig.reconnect()
        assert sink.calls == 2  # it retried after the error
        assert "serial port vanished" in capsys.readouterr().out

    def test_the_tui_alert_names_the_position_source_not_rigctld(self, monkeypatch):
        sink = self._Sink(tui=True)
        self._run(monkeypatch, sink)
        assert sink.alerts == [("serial port vanished", "position source")]


@pytest.fixture
def stub_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


class TestRealWidgetTree:
    def test_no_rig_poll_data_renders_on_the_real_panels(self, stub_workers):
        async def go() -> str:
            app = RigtopApp(rig=None, sinks=[], static_pos=STATIC, rig_name="878UVii+")
            async with app.run_test():
                app._apply_data(app._do_poll())  # real query_one, no mock
                return app.query_one(RigPanel).render().plain

        text = asyncio.run(go())
        assert "878UVii+" in text and "No CAT control" in text


class _AprsSink:
    """Stands in for AprsIsSink (found by type name); records start/close."""

    enabled = True
    connected = False
    _beacon_enabled = True

    def __init__(self):
        self.started = 0
        self.closed = 0

    def start(self):
        self.started += 1

    def close(self):
        self.closed += 1


_AprsSink.__name__ = "AprsIsSink"


class TestAprsAndPacketWithoutCat:
    def _run(self, rig, commands):
        async def go() -> tuple[MagicMock, _AprsSink]:
            sink = _AprsSink()
            app = RigtopApp(
                rig=rig,
                sinks=[sink],
                aprs_config=AprsConfig(enabled=True, freq=144.8, qsy_mode="FM"),
                packet_config=BbsConfig(enabled=True, freq=144.675, mode="PKTFM"),
            )
            async with app.run_test():
                app.notify = MagicMock()
                for cmd, args in commands:
                    getattr(app, cmd)(args)
                return app.notify, sink

        return asyncio.run(go())

    def test_aprs_on_without_a_rig_tells_the_operator_to_tune_by_hand(self, stub_workers):
        notify, sink = self._run(None, [("_cmd_aprs", ["on"])])
        assert sink.started == 1  # APRS itself still starts
        msg = notify.call_args.args[0]
        assert "no CAT" in msg and "144.800 MHz" in msg
        assert notify.call_args.kwargs["severity"] == "warning"

    def test_aprs_off_without_a_rig_is_clean(self, stub_workers):
        notify, sink = self._run(None, [("_cmd_aprs", ["on"]), ("_cmd_aprs", ["off"])])
        assert sink.closed == 1
        assert notify.call_args.args[0] == "APRS OFF"

    def test_packet_on_without_a_rig_tells_the_operator_to_tune_by_hand(self, stub_workers):
        notify, _ = self._run(None, [("_cmd_packet", ["on"])])
        msg = notify.call_args.args[0]
        assert "no CAT" in msg and "144.675 MHz" in msg and "PKTFM" in msg
        assert notify.call_args.kwargs["severity"] == "warning"

    def test_packet_off_without_a_rig_is_clean(self, stub_workers):
        notify, _ = self._run(None, [("_cmd_packet", ["on"]), ("_cmd_packet", ["off"])])
        assert notify.call_args.args[0].startswith("Packet OFF")

    def test_with_a_rig_the_qsy_is_reported_not_the_manual_hint(self, stub_workers):
        rig = MagicMock()
        rig.get_frequency.return_value = 145500000
        rig.get_mode.return_value = "FM"
        notify, _ = self._run(rig, [("_cmd_aprs", ["on"])])
        msg = notify.call_args.args[0]
        assert "no CAT" not in msg and "144.800 MHz" in msg
        rig.set_freq.assert_called_once_with(144800000)


class _CivProxySink:
    enabled = True

    def __init__(self):
        self.started = 0

    def connections(self):
        return [{"label": "CI-V", "kind": "proxy", "status": "stopped"}]

    def start(self):
        self.started += 1

    def close(self):
        pass


_CivProxySink.__name__ = "CivProxySink"


class TestCivProxyWithoutCat:
    def test_civ_on_is_refused_without_a_rig(self):
        sink = _CivProxySink()
        app = RigtopApp(rig=None, sinks=[sink])
        app.notify = MagicMock()
        app._cmd_civ(["on"])
        assert sink.started == 0
        assert app.notify.call_args.kwargs["severity"] == "error"
        assert "No rig" in app.notify.call_args.args[0]

    def test_civ_on_still_works_with_a_rig(self):
        sink = _CivProxySink()
        app = RigtopApp(rig=MagicMock(), sinks=[sink])
        app.notify = MagicMock()
        app._cmd_civ(["on"])
        assert sink.started == 1

    def test_civ_status_and_off_remain_available_without_a_rig(self):
        sink = _CivProxySink()
        app = RigtopApp(rig=None, sinks=[sink])
        app.notify = MagicMock()
        app._cmd_civ([])
        assert "CI-V" in app.notify.call_args.args[0]
        app._cmd_civ(["off"])
        assert "OFF" in app.notify.call_args.args[0]

    def test_a_configured_civ_proxy_sink_starts_disabled_without_cat(self):
        cfg = Config(
            rig=RigConfig(has_cat=False),
            sinks=[SinkConfig(type="civ_proxy"), SinkConfig(type="console")],
        )
        sinks, disabled = cli._create_sinks(cfg)
        civ, console = sinks
        assert id(civ) in disabled and id(console) not in disabled

    def test_a_civ_proxy_sink_is_not_touched_with_cat(self):
        cfg = Config(rig=RigConfig(has_cat=True), sinks=[SinkConfig(type="civ_proxy")])
        _sinks, disabled = cli._create_sinks(cfg)
        assert disabled == set()


class TestConnectionToast:
    def test_names_the_position_source_without_a_rig(self):
        app = _app()
        app._show_conn_error("gps2ip timed out")
        assert app.notify.call_args.args[0] == "position source: gps2ip timed out"

    def test_names_rigctld_with_a_rig(self):
        app = RigtopApp(rig=MagicMock(), sinks=[])
        app.notify = MagicMock()
        app._show_conn_error("timed out")
        assert app.notify.call_args.args[0] == "rigctld: timed out"


class TestSharedPositionPart:
    def test_rig_poll_result_carries_the_same_position_fields(self):
        rig = MagicMock()
        rig.get_position.return_value = STATIC
        rig.get_ptt.return_value = False
        rig.get_mode_and_passband.return_value = ("FM", 15000)
        rig.get_frequency.return_value = 144800000
        app = RigtopApp(rig=rig, sinks=[], meters=False)
        app.call_from_thread = MagicMock()
        res = app._do_poll()
        assert res["pos"] == STATIC and res["gps_src"] == "rig"
        assert res["source_label"] == str(rig)
        assert res["grid"] and res["location"] is not None
