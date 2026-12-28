"""Unit tests for rigtop.config — TOML loading and validation."""

import textwrap
from pathlib import Path

import pytest

from rigtop.config import (
    AprsConfig,
    BbsConfig,
    Config,
    GpsConfig,
    GpsStaticConfig,
    LogLevel,
    RigConfig,
    RigctldConfig,
    SinkConfig,
    WatchdogConfig,
    load_config,
)


class TestDefaults:
    def test_config_defaults(self):
        cfg = Config()
        assert cfg.interval == 0.5
        assert cfg.once is False
        assert cfg.meters is True
        assert cfg.log_level == LogLevel.WARNING

    def test_rig_defaults(self):
        rig = RigConfig()
        assert rig.host == "127.0.0.1"
        assert rig.port == 4532
        assert rig.name == "default"

    def test_sink_default_type(self):
        cfg = Config()
        assert len(cfg.sinks) == 1
        assert cfg.sinks[0].type == "tui"

    def test_aprsis_default_port(self):
        sink = SinkConfig(type="aprsis")
        assert sink.port == 14580

    def test_gpsd_default_port(self):
        sink = SinkConfig(type="gpsd")
        assert sink.port == 2947

    def test_wsjtx_default_port(self):
        sink = SinkConfig(type="wsjtx")
        assert sink.port == 2237

    def test_nmea_default_port(self):
        sink = SinkConfig(type="nmea")
        assert sink.port == 10110

    def test_tui_sink_port_zero(self):
        sink = SinkConfig(type="tui")
        assert sink.port == 0


class TestLoadConfig:
    def test_load_none_with_no_toml_returns_defaults(self, tmp_path, monkeypatch):
        # load_config(None) auto-discovers rigtop.toml; returns defaults if absent
        monkeypatch.chdir(tmp_path)
        cfg = load_config(None)
        assert isinstance(cfg, Config)
        assert cfg.rig.host == "127.0.0.1"

    def test_load_empty_toml(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text("", encoding="utf-8")
        cfg = load_config(f)
        assert cfg.interval == 2.0  # file default, not dataclass default

    def test_general_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [general]
            interval = 1.0
            meters = false
            log_level = "DEBUG"
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.interval == 1.0
        assert cfg.meters is False
        assert cfg.log_level == LogLevel.DEBUG

    def test_mouse_defaults_on_and_can_be_disabled(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text("", encoding="utf-8")
        assert load_config(f).mouse is True
        f.write_text("[general]\nmouse = false\n", encoding="utf-8")
        assert load_config(f).mouse is False

    def test_single_rig_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [rig]
            name = "IC-705"
            host = "192.168.1.10"
            port = 4532
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.rig.name == "IC-705"
        assert cfg.rig.host == "192.168.1.10"

    def test_multiple_rigs_array(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[rig]]
            name = "rig1"
            host = "127.0.0.1"
            [[rig]]
            name = "rig2"
            host = "192.168.1.2"
        """), encoding="utf-8")
        cfg = load_config(f)
        assert len(cfg.rigs) == 2
        assert cfg.rig.name == "rig1"  # first is selected

    def test_select_rig_by_name(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[rig]]
            name = "alpha"
            host = "10.0.0.1"
            [[rig]]
            name = "beta"
            host = "10.0.0.2"
        """), encoding="utf-8")
        cfg = load_config(f)
        cfg.select_rig("beta")
        assert cfg.rig.name == "beta"
        assert cfg.rig.host == "10.0.0.2"

    def test_select_rig_unknown_raises(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text("[rig]\nname = \"main\"\n", encoding="utf-8")
        cfg = load_config(f)
        with pytest.raises(ValueError, match="Unknown rig"):
            cfg.select_rig("ghost")

    def test_aprs_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [aprs]
            enabled = true
            freq = 144.800
            qsy_mode = "FM"
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.aprs is not None
        assert cfg.aprs.enabled is True
        assert cfg.aprs.freq == pytest.approx(144.800)
        assert cfg.aprs.qsy_mode == "FM"
        assert cfg.aprs.qsy_on_start is True  # as before the setting existed

    def test_aprs_qsy_on_start_can_be_turned_off(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text("[aprs]\nenabled = true\nqsy_on_start = false\n", encoding="utf-8")
        assert load_config(f).aprs.qsy_on_start is False

    def test_gps_fallback_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [gps_fallback]
            host = "192.168.1.50"
            port = 11123
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.gps_fallback is not None
        assert cfg.gps_fallback.host == "192.168.1.50"

    def test_gps_static_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [gps_static]
            lat = 59.33
            lon = 18.07
            alt = 20.0
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.gps_static is not None
        assert cfg.gps_static.lat == pytest.approx(59.33)

    def test_sink_disabled_kept(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[sink]]
            type = "tui"
            [[sink]]
            type = "wsjtx"
            enabled = false
        """), encoding="utf-8")
        cfg = load_config(f)
        assert len(cfg.sinks) == 2
        assert cfg.sinks[1].type == "wsjtx"
        assert cfg.sinks[1].enabled is False

    def test_watchdog_section(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [watchdog]
            tx_timeout = 60
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.watchdog is not None
        assert cfg.watchdog.tx_timeout == 60

    def test_auto_discover_finds_toml_in_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        f = tmp_path / "rigtop.toml"
        f.write_text("[general]\ninterval = 3.0\n", encoding="utf-8")
        cfg = load_config(None)
        assert cfg.interval == 3.0


class TestPerRigRigctld:
    def test_per_rig_rigctld_parsed(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[rig]]
            name = "ic705"
            host = "127.0.0.1"
            port = 4532

            [rig.rigctld]
            model = 3085
            serial_port = "COM9"
            baud_rate = 19200

            [[rig]]
            name = "ft991"
            host = "127.0.0.1"
            port = 4533

            [rig.rigctld]
            model = 1035
            serial_port = "COM12"
            baud_rate = 38400
        """), encoding="utf-8")
        cfg = load_config(f)
        assert len(cfg.rigs) == 2
        ic = cfg.rigs[0]
        ft = cfg.rigs[1]
        assert ic.rigctld is not None
        assert ic.rigctld.model == 3085
        assert ic.rigctld.serial_port == "COM9"
        assert ft.rigctld is not None
        assert ft.rigctld.model == 1035
        assert ft.rigctld.serial_port == "COM12"

    def test_select_rig_switches_per_rig_rigctld(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[rig]]
            name = "ic705"
            [rig.rigctld]
            model = 3085
            serial_port = "COM9"
            baud_rate = 19200

            [[rig]]
            name = "ft991"
            [rig.rigctld]
            model = 1035
            serial_port = "COM12"
            baud_rate = 38400
        """), encoding="utf-8")
        cfg = load_config(f)
        cfg.select_rig("ft991")
        assert cfg.rig.name == "ft991"
        assert cfg.rig.rigctld is not None
        assert cfg.rig.rigctld.model == 1035

    def test_global_rigctld_fallback(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [[rig]]
            name = "main"
            host = "127.0.0.1"
            port = 4532

            [rigctld]
            model = 3085
            serial_port = "COM9"
            baud_rate = 19200
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.rig.rigctld is None   # no per-rig rigctld
        assert cfg.rigctld is not None   # global fallback present
        assert cfg.rigctld.model == 3085

    def test_rig_without_rigctld_has_none(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(textwrap.dedent("""\
            [rig]
            name = "simple"
            host = "127.0.0.1"
            port = 4532
        """), encoding="utf-8")
        cfg = load_config(f)
        assert cfg.rig.rigctld is None


class TestValidation:
    def test_invalid_log_level(self):
        with pytest.raises(Exception):
            Config(log_level="VERBOSE")

    def test_gps_static_lat_out_of_range(self):
        with pytest.raises(Exception):
            GpsStaticConfig(lat=91.0, lon=0.0)

    def test_gps_static_lon_out_of_range(self):
        with pytest.raises(Exception):
            GpsStaticConfig(lat=0.0, lon=181.0)

    def test_watchdog_min_timeout(self):
        with pytest.raises(Exception):
            WatchdogConfig(tx_timeout=5)  # min is 10

    def test_rigctld_invalid_baud(self):
        with pytest.raises(Exception):
            RigctldConfig(baud_rate=99999)


class TestNoMouseFlag:
    def test_flag_disables_mouse_capture(self):
        from rigtop.cli import _apply_cli_overrides, build_parser

        parser = build_parser()
        cfg, _ = _apply_cli_overrides(Config(), parser.parse_args(["--no-mouse"]))
        assert cfg.mouse is False
        cfg, _ = _apply_cli_overrides(Config(), parser.parse_args([]))
        assert cfg.mouse is True
