"""Per-rig [rig.direwolf] overlaid on the global [direwolf]."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import ClassVar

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
        cfg = _load(tmp_path, TWO_RIGS)
        eff = cfg.effective_direwolf()
        assert eff is not None
        assert eff.aprs_config == "digirig-aprs.conf"  # from the rig block
        assert eff.packet_config == "global-packet.conf"  # inherited
        assert eff.port == 8001 and eff.install_path == "c:\\direwolf"  # inherited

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

    def test_overlay_never_modifies_the_global_block(self, tmp_path):
        cfg = _load(tmp_path, TWO_RIGS)
        cfg.effective_direwolf()
        assert cfg.direwolf is not None and cfg.direwolf.aprs_config == "global-aprs.conf"


class _Launcher:
    seen: ClassVar[dict] = {}

    def __init__(self, **kw):
        type(self).seen = kw


class TestCli:
    def test_launcher_uses_the_rig_override(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cli, "DirewolfLauncher", _Launcher)
        cfg = _load(tmp_path, TWO_RIGS)
        launcher, _buf = cli._make_dw_launcher(cfg, tmp_path)
        assert launcher is not None
        assert _Launcher.seen["source_configs"] == {
            "aprs": Path("digirig-aprs.conf"),
            "packet": Path("global-packet.conf"),
        }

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
            """,
        )
        cfg2, _ = cli._apply_cli_overrides(cfg, cli.build_parser().parse_args(["--no-direwolf"]))
        eff = cfg2.effective_direwolf()
        assert eff is not None and not eff.install_path
        assert cli._make_dw_launcher(cfg2, tmp_path) == (None, None)
