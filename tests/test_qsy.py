"""A rig that rejects the APRS/packet frequency (an HF rig asked for 2 m) keeps its mode."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest

from rigtop import cli
from rigtop.config import AprsConfig, BbsConfig, Config
from rigtop.sinks.tui import RigtopApp

APRS = AprsConfig(enabled=True, freq=144.8, qsy_mode="FM")


class FakeRig:
    """Remembers its frequency and mode; tunes only within *bands* (Hz)."""

    def __init__(self, *bands: tuple[int, int]):
        self.bands = bands
        self.freq = 3_600_000
        self.mode = "PKTUSB"

    def set_freq(self, hz: int) -> bool:
        ok = any(low <= hz <= high for low, high in self.bands)
        if ok:
            self.freq = hz
        return ok

    def set_mode(self, mode: str) -> bool:
        self.mode = mode
        return True

    def get_frequency(self) -> str:
        return str(self.freq)

    def get_mode(self) -> str:
        return self.mode


HF = (30_000, 74_800_000)
VHF = (144_000_000, 146_000_000)


class _AprsSink:
    enabled = True
    connected = False
    _beacon_enabled = True

    def start(self):
        pass

    def close(self):
        pass


_AprsSink.__name__ = "AprsIsSink"  # the TUI finds APRS sinks by type name


@pytest.fixture
def stub_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


def _run_commands(rig: FakeRig, *commands: tuple[str, str]) -> MagicMock:
    async def go() -> MagicMock:
        app = RigtopApp(
            rig=rig,
            sinks=[_AprsSink()],
            aprs_config=APRS,
            packet_config=BbsConfig(enabled=True, freq=144.675, mode="PKTFM"),
        )
        async with app.run_test():
            app.notify = MagicMock()
            for name, arg in commands:
                getattr(app, name)([arg])
            return app.notify

    return asyncio.run(go())


class TestStartup:
    def test_an_hf_rig_is_left_alone(self):
        rig = FakeRig(HF)
        cli._apply_qsy(Config(aprs=APRS), rig)
        assert (rig.freq, rig.mode) == (3_600_000, "PKTUSB")

    def test_a_vhf_rig_gets_the_frequency_and_the_mode(self):
        rig = FakeRig(HF, VHF)
        cli._apply_qsy(Config(aprs=APRS), rig)
        assert (rig.freq, rig.mode) == (144_800_000, "FM")

    def test_a_mode_without_a_frequency_is_still_set(self):
        rig = FakeRig(HF)
        cli._apply_qsy(Config(aprs=AprsConfig(enabled=True, qsy_mode="FM")), rig)
        assert (rig.freq, rig.mode) == (3_600_000, "FM")


@pytest.mark.parametrize(
    ("command", "freq", "on_air", "mode"),
    [
        ("_cmd_aprs", "144.800 MHz", 144_800_000, "FM"),
        ("_cmd_packet", "144.675 MHz", 144_675_000, "PKTFM"),
    ],
)
class TestCommands:
    def test_an_hf_rig_is_left_alone_and_the_operator_warned(
        self, stub_workers, command, freq, on_air, mode
    ):
        rig = FakeRig(HF)
        notify = _run_commands(rig, (command, "on"))
        assert (rig.freq, rig.mode) == (3_600_000, "PKTUSB")
        assert f"rig did not accept {freq}" in notify.call_args.args[0]
        assert notify.call_args.kwargs["severity"] == "warning"

    def test_a_vhf_rig_gets_both_and_is_restored(self, stub_workers, command, freq, on_air, mode):
        rig = FakeRig(HF, VHF)
        notify = _run_commands(rig, (command, "on"))
        assert (rig.freq, rig.mode) == (on_air, mode)
        assert freq in notify.call_args.args[0] and mode in notify.call_args.args[0]

        rig = FakeRig(HF, VHF)
        _run_commands(rig, (command, "on"), (command, "off"))
        assert (rig.freq, rig.mode) == (3_600_000, "PKTUSB")
