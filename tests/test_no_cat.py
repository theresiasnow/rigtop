"""Radios without CAT control (has_cat = false): the rig is None and nothing may touch it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import rigtop.app as app_module
from rigtop import cli
from rigtop.app import collect_meters, resolve_position
from rigtop.config import AprsConfig, Config, RigConfig, RigctldConfig, load_config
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
            ("_cmd_att", ["on"]),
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
            def __init__(self, host, port):
                made.append((host, port))

            def connect(self):
                pass

        monkeypatch.setattr(cli, "RigctldSource", Src)
        assert cli._connect_rig(_cfg(has_cat=True), None) is not None
        assert made == [("127.0.0.1", 4532)]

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

    def test_shutdown_without_a_rig(self):
        cli._shutdown(cli.AppResources(rig=None))  # must not raise
