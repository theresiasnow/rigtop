"""Per-rig [rig.direwolf] overlaid on the global [direwolf]."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import ClassVar

import pytest

from rigtop import cli
from rigtop.config import Config, DirewolfConfig, RigConfig, load_config


def _load(tmp_path: Path, text: str) -> Config:
    f = tmp_path / "rigtop.toml"
    f.write_text(textwrap.dedent(text), encoding="utf-8")
    return load_config(f)


TWO_RIGS = """\
    [direwolf]
    host = "127.0.0.1"
    port = 8001
    install_path = "c:\\\\direwolf"
    aprs_config = "global-aprs.conf"
    packet_config = "global-packet.conf"

    [[rig]]
    name = "ic705"
    [rig.direwolf]
    aprs_config = "digirig-aprs.conf"

    [[rig]]
    name = "ft991"
"""


class TestEffective:
    def test_neither_configured_is_none(self):
        assert Config().effective_direwolf() is None

    def test_global_only_is_used_as_is(self):
        cfg = Config(direwolf=DirewolfConfig(port=9001))
        assert cfg.effective_direwolf() == cfg.direwolf

    def test_rig_only_is_used_as_is(self):
        dw = DirewolfConfig(install_path="c:\\dw")
        cfg = Config(rig=RigConfig(direwolf=dw))
        assert cfg.effective_direwolf() == dw

    def test_rig_overrides_only_the_keys_it_sets(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            host = "127.0.0.1"
            port = 8001
            install_path = "c:\\\\direwolf"
            [[rig]]
            name = "a"
            [rig.direwolf]
            port = 8011
            """,
        )
        eff = cfg.effective_direwolf()
        assert eff is not None
        assert eff.port == 8011  # from the rig block
        assert eff.host == "127.0.0.1" and eff.install_path == "c:\\direwolf"  # inherited

    def test_a_rig_that_sets_one_profile_config_owns_both(self, tmp_path):
        # aprs_config/packet_config pick one radio's sound card and PTT: never mix radios.
        cfg = _load(tmp_path, TWO_RIGS)
        eff = cfg.effective_direwolf()
        assert eff is not None
        assert eff.aprs_config == "digirig-aprs.conf"
        assert eff.packet_config is None  # NOT the global radio's packet config
        assert eff.port == 8001 and eff.install_path == "c:\\direwolf"  # still inherited

    def test_setting_only_packet_config_unsets_the_aprs_profile(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            aprs_config = "global-aprs.conf"
            packet_config = "global-packet.conf"
            [[rig]]
            name = "a"
            [rig.direwolf]
            packet_config = "mine-packet.conf"
            """,
        )
        eff = cfg.effective_direwolf()
        assert eff is not None
        assert (eff.aprs_config, eff.packet_config) == (None, "mine-packet.conf")

    def test_a_rig_that_sets_no_profile_config_inherits_both(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            aprs_config = "global-aprs.conf"
            packet_config = "global-packet.conf"
            [[rig]]
            name = "a"
            [rig.direwolf]
            port = 8011
            """,
        )
        eff = cfg.effective_direwolf()
        assert eff is not None
        assert (eff.aprs_config, eff.packet_config) == ("global-aprs.conf", "global-packet.conf")
        assert not cfg.rig_owns_direwolf_profiles()

    def test_rig_owns_profiles_only_when_it_sets_one(self, tmp_path):
        assert _load(tmp_path, TWO_RIGS).rig_owns_direwolf_profiles()
        assert not Config().rig_owns_direwolf_profiles()

    def test_an_explicit_value_equal_to_the_default_still_overrides(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            port = 9001
            [[rig]]
            name = "a"
            [rig.direwolf]
            port = 8001
            """,
        )
        eff = cfg.effective_direwolf()
        assert eff is not None and eff.port == 8001

    def test_selecting_another_rig_changes_the_result(self, tmp_path):
        cfg = _load(tmp_path, TWO_RIGS)
        cfg.select_rig("ft991")
        eff = cfg.effective_direwolf()
        assert eff is not None and eff.aprs_config == "global-aprs.conf"
        assert eff.packet_config == "global-packet.conf"  # the rig without a block: all global

    def test_overlay_never_modifies_the_global_block(self, tmp_path):
        cfg = _load(tmp_path, TWO_RIGS)
        cfg.effective_direwolf()
        assert cfg.direwolf is not None and cfg.direwolf.aprs_config == "global-aprs.conf"


class _Launcher:
    seen: ClassVar[dict] = {}

    def __init__(self, **kw):
        type(self).seen = kw


@pytest.fixture(autouse=True)
def _reset_launcher():
    _Launcher.seen = {}


class TestCli:
    def test_launcher_uses_the_rig_override(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli, "DirewolfLauncher", _Launcher)
        cfg = _load(tmp_path, TWO_RIGS)
        launcher, _buf = cli._make_dw_launcher(cfg, tmp_path)
        assert launcher is not None
        assert _Launcher.seen["source_configs"] == {"aprs": Path("digirig-aprs.conf")}
        assert _Launcher.seen["strict_profiles"] is True
        assert _Launcher.seen["kiss_port"] == 8001

    def test_launcher_can_be_enabled_by_the_rig_block_alone(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli, "DirewolfLauncher", _Launcher)
        cfg = _load(
            tmp_path,
            """\
            [[rig]]
            name = "a"
            [rig.direwolf]
            install_path = "c:\\\\dw"
            """,
        )
        launcher, _ = cli._make_dw_launcher(cfg, tmp_path)
        assert launcher is not None
        assert _Launcher.seen["install_path"] == "c:\\dw"
        assert _Launcher.seen["strict_profiles"] is False  # sets no profile config

    def test_no_install_path_anywhere_means_no_launcher(self, tmp_path):
        assert cli._make_dw_launcher(Config(), tmp_path) == (None, None)

    def test_client_uses_the_rig_host_and_port(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            port = 8001
            [[rig]]
            name = "a"
            [rig.direwolf]
            host = "10.0.0.5"
            port = 8011
            """,
        )
        client = cli._make_dw_client(cfg)
        assert client is not None
        assert (client._host, client._port) == ("10.0.0.5", 8011)

    def test_no_client_without_any_direwolf_config(self):
        assert cli._make_dw_client(Config()) is None

    def test_no_direwolf_flag_clears_every_install_path(self, tmp_path):
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            install_path = "c:\\\\dw"
            [[rig]]
            name = "a"
            [rig.direwolf]
            install_path = "c:\\\\dw2"
            [[rig]]
            name = "b"
            [rig.direwolf]
            install_path = "c:\\\\dw3"
            """,
        )
        cfg2, _ = cli._apply_cli_overrides(cfg, cli.build_parser().parse_args(["--no-direwolf"]))
        assert all(not r.direwolf.install_path for r in cfg2.rigs)
        for name in ("a", "b"):
            cfg2.select_rig(name)  # whichever rig is chosen, the launcher stays off
            assert cli._make_dw_launcher(cfg2, tmp_path) == (None, None)


def _dw_install(tmp_path: Path, **confs: str) -> tuple[Path, dict[str, Path]]:
    install = tmp_path / "dw"
    install.mkdir()
    sources = {}
    for profile, text in confs.items():
        p = tmp_path / f"{profile}.conf"
        p.write_text(text, encoding="utf-8")
        sources[profile] = p
    return install, sources


class TestLauncherGuards:
    def test_strict_profiles_refuse_the_shared_default_for_a_missing_profile(self, tmp_path):
        from rigtop.direwolf_launcher import DirewolfLauncher

        install, sources = _dw_install(tmp_path, aprs="MYCALL N0CALL\n")
        (install / "direwolf-packet.conf").write_text("MYCALL OTHER\n", encoding="utf-8")
        lnchr = DirewolfLauncher(
            install_path=str(install),
            config_dir=tmp_path,
            source_configs={"aprs": sources["aprs"]},
            strict_profiles=True,
        )
        with pytest.raises(FileNotFoundError, match="packet_config"):
            lnchr.generate_active_config("packet")
        lnchr.generate_active_config("aprs")  # the profile the rig does name still works

    def test_without_strict_profiles_the_shared_default_is_still_used(self, tmp_path):
        from rigtop.direwolf_launcher import DirewolfLauncher

        install, sources = _dw_install(tmp_path, aprs="MYCALL N0CALL\n")
        (install / "direwolf-packet.conf").write_text("MYCALL OTHER\n", encoding="utf-8")
        lnchr = DirewolfLauncher(
            install_path=str(install), config_dir=tmp_path, source_configs={"aprs": sources["aprs"]}
        )
        assert lnchr.generate_active_config("packet").is_file()

    @pytest.mark.parametrize(
        ("conf", "ok"),
        [
            ("KISSPORT 8011\n", True),
            ("kissport 8011\n", True),
            ("KISSPORT 8001\n", False),
            ("#KISSPORT 8001\nKISSPORT 8011\n", True),  # a commented line is not a setting
            ("MYCALL N0CALL\n", True),  # no KISSPORT line: nothing to compare
        ],
    )
    def test_kiss_port_in_the_source_config_must_match_the_clients(self, tmp_path, conf, ok):
        from rigtop.direwolf_launcher import DirewolfLauncher

        install, sources = _dw_install(tmp_path, aprs=conf)
        lnchr = DirewolfLauncher(
            install_path=str(install),
            config_dir=tmp_path,
            source_configs={"aprs": sources["aprs"]},
            kiss_port=8011,
        )
        if ok:
            assert lnchr.generate_active_config("aprs").is_file()
        else:
            with pytest.raises(RuntimeError, match="KISSPORT 8001"):
                lnchr.generate_active_config("aprs")

    def test_kiss_port_is_not_checked_without_one(self, tmp_path):
        from rigtop.direwolf_launcher import DirewolfLauncher

        install, sources = _dw_install(tmp_path, aprs="KISSPORT 9999\n")
        lnchr = DirewolfLauncher(
            install_path=str(install), config_dir=tmp_path, source_configs={"aprs": sources["aprs"]}
        )
        assert lnchr.generate_active_config("aprs").is_file()

    def test_each_rig_writes_its_own_active_file(self, tmp_path):
        from rigtop.direwolf_launcher import DirewolfLauncher

        install, sources = _dw_install(tmp_path, aprs="MYCALL N0CALL\n")
        make = lambda tag: DirewolfLauncher(  # noqa: E731
            install_path=str(install),
            config_dir=tmp_path,
            source_configs={"aprs": sources["aprs"]},
            rig_tag=tag,
        )
        a, b, legacy = make("ic705"), make("ft991"), make("")
        paths = {
            a.generate_active_config("aprs").name,
            b.generate_active_config("aprs").name,
            legacy.generate_active_config("aprs").name,
        }
        assert paths == {
            "direwolf-ic705-aprs-active.conf",
            "direwolf-ft991-aprs-active.conf",
            "direwolf-aprs-active.conf",  # a single rig keeps today's name
        }


class TestCliWiring:
    def test_rig_tag_only_with_several_rigs(self, tmp_path):
        one = _load(tmp_path, '[[rig]]\nname = "IC 705"\n')
        assert cli._rig_tag(one) == ""
        two = _load(tmp_path, '[[rig]]\nname = "IC 705"\n[[rig]]\nname = "FT-991A"\n')
        assert cli._rig_tag(two) == "ic-705"
        two.select_rig("FT-991A")
        assert cli._rig_tag(two) == "ft-991a"

    def test_launcher_receives_the_rig_tag_and_effective_port(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli, "DirewolfLauncher", _Launcher)
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            install_path = "c:\\\\dw"
            [[rig]]
            name = "a"
            [rig.direwolf]
            port = 8011
            [[rig]]
            name = "b"
            """,
        )
        cli._make_dw_launcher(cfg, tmp_path)
        assert _Launcher.seen["kiss_port"] == 8011
        assert _Launcher.seen["rig_tag"] == "a"
        assert _Launcher.seen["strict_profiles"] is False


class TestEffectiveRigctld:
    def test_rig_block_replaces_the_global_one_outright(self):
        from rigtop.config import RigctldConfig

        glob = RigctldConfig(model=3085, serial_port="COM3", baud_rate=38400)
        mine = RigctldConfig(model=1035)
        cfg = Config(rigctld=glob, rig=RigConfig(rigctld=mine))
        eff = cfg.effective_rigctld()
        assert eff is mine
        assert (eff.serial_port, eff.baud_rate) != ("COM3", 38400)  # nothing inherited

    def test_global_block_when_the_rig_has_none(self):
        from rigtop.config import RigctldConfig

        glob = RigctldConfig(model=3085)
        assert Config(rigctld=glob).effective_rigctld() is glob
        assert Config().effective_rigctld() is None


class TestStartRigctldUsesTheEffectiveBlock:
    def test_rig_block_beats_the_global_one(self, tmp_path, monkeypatch):
        seen = {}

        class FakeRigctld:
            def __init__(self, **kw):
                seen.update(kw)

            def start(self):
                pass

        monkeypatch.setattr(cli, "RigctldLauncher", FakeRigctld)
        cfg = _load(
            tmp_path,
            """\
            [rigctld]
            model = 3085
            [[rig]]
            name = "a"
            [rig.rigctld]
            model = 1035
            """,
        )
        launcher, _buf = cli._start_rigctld(cfg)
        assert launcher is not None and seen["model"] == 1035


class TestTuiRefusesAnUnsetProfile:
    def test_start_direwolf_reports_the_rig_has_no_such_profile_and_starts_nothing(self, tmp_path):
        from unittest.mock import MagicMock

        from rigtop.direwolf_launcher import DirewolfLauncher
        from rigtop.sinks.tui import RigtopApp

        install, sources = _dw_install(tmp_path, aprs="MYCALL N0CALL\n")
        (install / "direwolf-packet.conf").write_text("MYCALL OTHER\n", encoding="utf-8")
        lnchr = DirewolfLauncher(
            install_path=str(install),
            config_dir=tmp_path,
            source_configs={"aprs": sources["aprs"]},
            strict_profiles=True,
        )
        lnchr.switch_config = MagicMock()  # must never be reached
        app = RigtopApp(rig=MagicMock(), sinks=[], dw_launcher=lnchr)
        app.notify = MagicMock()
        app._start_direwolf("packet")
        lnchr.switch_config.assert_not_called()
        assert app.notify.call_args.kwargs["severity"] == "error"
        assert "packet_config" in app.notify.call_args.args[0]


class TestNoCatRigWithItsOwnDirewolf:
    """The motivating setup: a radio with no CAT behind a Digirig, running Direwolf."""

    def test_launcher_and_client_use_the_rigs_profile_and_no_rigctld_starts(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(cli, "DirewolfLauncher", _Launcher)
        monkeypatch.setattr(cli, "RigctldLauncher", lambda **kw: pytest.fail("no CAT: no rigctld"))
        cfg = _load(
            tmp_path,
            """\
            [direwolf]
            install_path = "c:\\\\dw"
            aprs_config = "global-aprs.conf"
            [[rig]]
            name = "878UVii+"
            has_cat = false
            [rig.direwolf]
            aprs_config = "digirig-aprs.conf"
            port = 8011
            """,
        )
        launcher, _ = cli._make_dw_launcher(cfg, tmp_path)
        assert launcher is not None
        assert _Launcher.seen["source_configs"] == {"aprs": Path("digirig-aprs.conf")}
        assert _Launcher.seen["strict_profiles"] is True
        assert cli._start_rigctld(cfg) == (None, None)
        client = cli._make_dw_client(cfg)
        assert client is not None and client._port == 8011
