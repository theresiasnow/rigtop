"""FIL1-3 and filter width: CI-V frames, the commands, the button and the poll."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from textual.widgets import Button

from rigtop import cli
from rigtop.config import Config, RigConfig, RigctldConfig
from rigtop.sinks import tui
from rigtop.sinks.tui import RigCommandPanel, RigtopApp
from rigtop.sources.icom_civ import IcomFilter
from rigtop.sources.rigctld import RigctldSource
from tests.test_rigctld import FakeRigctld

USB, AM, CW, RTTY, FM, WFM = 0x01, 0x02, 0x03, 0x04, 0x05, 0x06


class Radio(dict):
    """rigctld replies from a small Icom radio that remembers mode, filter and widths."""

    def __init__(self, address=0x94, mode=USB, data=0, number=2):
        super().__init__()
        self.address, self.mode, self.data, self.number = address, mode, data, number
        self.steps = {1: 0x34, 2: 0x28, 3: 0x22}  # 3000, 2400 and 1800 Hz
        self.ptt = "0"
        self.first: list[bytes] = []  # frames that arrive before the answer
        self.echo = False  # CI-V USB Echo Back
        self.buffer = b""  # what rigctld has not read yet; send_raw does not empty it
        self.refuse = False
        self.sets: list[str] = []

    def _answer(self, body: bytes) -> bytes:
        if body == b"\x26\x00":
            return body + bytes((self.mode, self.data, self.number))
        if body == b"\x1a\x03":
            return body + bytes((self.steps[self.number],))
        self.sets.append(body.hex())
        if self.refuse:
            return b"\xfa"
        if body[:2] == b"\x26\x00":
            self.mode, self.data, self.number = body[2:]
        elif body[:2] == b"\x1a\x03":
            self.steps[self.number] = body[2]
        return b"\xfb"

    def get(self, cmd, default=None):
        if cmd == "+\\get_ptt" or cmd == "+t":
            return f"get_ptt:\nPTT: {self.ptt}\nRPRT 0\n"
        if cmd == "+l STRENGTH":
            self.buffer = b""
            return "get_level: STRENGTH\n-20\nRPRT 0\n"
        if not cmd.startswith("+\\send_raw "):
            return default
        until = cmd.split()[1]
        sent = bytes(int(t, 16) for t in cmd.split()[2].split(":"))
        assert sent[:4] == bytes((0xFE, 0xFE, self.address, 0xE0)) and sent[-1] == 0xFD
        reply = b"\xfe\xfe\xe0" + bytes((self.address,)) + self._answer(sent[4:-1]) + b"\xfd"
        first = self.first.pop(0) if self.first else b""
        self.buffer += (sent if self.echo else b"") + first + reply
        size = self.buffer.index(0xFD) + 1 if until == "0xFD" else int(until)
        got, self.buffer = self.buffer[:size], self.buffer[size:]
        if len(got) < size:
            return "send_raw: ...\nRPRT -5\n"
        listed = " ".join(f"0x{b:02x}" for b in got)
        return f"send_raw: ...\nSend raw answer: {listed} \nRPRT 0\n"


@pytest.fixture
def connect():
    made = []

    def _connect(radio, civ_address=0x94):
        srv = FakeRigctld()
        srv.replies = radio
        rig = RigctldSource("127.0.0.1", srv.port, timeout=1.0, civ_address=civ_address)
        rig.connect()
        made.append((srv, rig))
        return rig

    yield _connect
    for srv, rig in made:
        rig.close()
        srv.close()


class TestWidthSteps:
    @pytest.mark.parametrize(
        ("mode", "hz", "step"),
        [
            (USB, 50, 0),
            (USB, 500, 9),
            (USB, 600, 10),
            (USB, 2400, 28),
            (USB, 3600, 40),
            (RTTY, 2700, 31),
            (AM, 200, 0),
            (AM, 10_000, 49),
        ],
    )
    def test_both_ways(self, mode, hz, step):
        fil = IcomFilter(mode, 0, 1)
        assert fil.width_step(hz) == step
        assert fil.step_width(step) == hz

    def test_every_allowed_width_is_within_half_a_step(self):
        for mode in (USB, CW, RTTY, AM):
            fil = IcomFilter(mode, 0, 1)
            low, high = fil.width_limits
            for hz in range(low, high + 1):
                got = fil.step_width(fil.width_step(hz))
                assert low <= got <= high
                assert abs(got - hz) <= (100 if mode == AM else 50)

    def test_fm_widths_are_fixed(self):
        assert [IcomFilter(FM, 0, n).fixed_width for n in (1, 2, 3)] == [15_000, 10_000, 7000]
        assert IcomFilter(FM, 0, 1).width_limits is None


class TestRadio:
    def test_choosing_a_filter_keeps_mode_and_data(self, connect):
        radio = Radio(data=1)
        rig = connect(radio)
        assert rig.set_filter(rig.get_filter(), 3)
        assert radio.sets == ["2600010103"]
        assert rig.get_filter() == IcomFilter(USB, 1, 3)

    def test_width_is_sent_as_bcd(self, connect):
        radio = Radio()
        rig = connect(radio)
        assert rig.set_filter_width(rig.get_filter(), 2700)
        assert radio.sets == ["1a0331"]
        assert rig.get_filter_width(rig.get_filter()) == 2700

    def test_ic705_address(self, connect):
        assert connect(Radio(address=0xA4), 0xA4).get_filter() == IcomFilter(USB, 0, 2)

    def test_a_frame_from_the_dial_is_skipped(self, connect):
        radio = Radio()
        radio.first = [bytes.fromhex("fefe0094000000500045fd")]
        assert connect(radio).get_filter() == IcomFilter(USB, 0, 2)

    def test_echo_back_makes_no_difference(self, connect):
        radio = Radio()
        radio.echo = True
        rig = connect(radio)
        for number in (1, 3):
            now = rig.get_filter()
            assert rig.set_filter(now, number)
            assert rig.set_filter_width(now, 500)
            assert rig.get_filter_width(now) == 500
            assert rig.get_filter().number == number
            assert radio.buffer == b"", "the next command would read this"
        assert radio.steps == {1: 0x09, 2: 0x28, 3: 0x09}

    def test_a_refusal_with_echo(self, connect):
        radio = Radio()
        radio.echo = radio.refuse = True
        rig = connect(radio)
        assert not rig.set_filter(rig.get_filter(), 1)
        assert radio.number == 2

    def test_the_dial_turned_with_echo(self, connect):
        radio = Radio()
        radio.echo = True
        rig = connect(radio)
        rig.get_filter()
        radio.first = [bytes.fromhex("fefe0094000000500045fd")]
        assert rig.get_filter() == IcomFilter(USB, 0, 2)
        assert radio.buffer == b""

    def test_echo_switched_while_running(self, connect):
        radio = Radio()
        rig = connect(radio)
        for radio.echo in (True, False, True):
            found = [rig.get_filter(), rig.get_filter()]
            assert found[1] == IcomFilter(USB, 0, 2)

    def test_refused_is_not_accepted(self, connect):
        radio = Radio()
        radio.refuse = True
        rig = connect(radio)
        assert not rig.set_filter(rig.get_filter(), 1)

    def test_other_radios_are_not_asked(self, connect):
        assert connect(Radio(), None).get_filter() is None


@pytest.mark.parametrize(
    ("name", "model", "address"),
    [
        ("home", 3073, 0x94),
        ("IC-705", 3085, 0xA4),
        ("IC-7300", None, 0x94),
        ("IC-705", None, 0xA4),
        ("ic-7300", 1035, None),
        ("878UVII", None, None),
    ],
)
def test_address_follows_the_configured_radio(name, model, address, monkeypatch):
    made = {}
    monkeypatch.setattr(cli, "RigctldSource", lambda **kw: made.update(kw) or MagicMock())
    rigctld = RigctldConfig(model=model) if model else None
    cli._connect_rig(Config(rigs=[RigConfig(name=name, rigctld=rigctld)]), None)
    assert made["civ_address"] == address


@pytest.fixture
def run(connect, monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)

    def _run(radio, *steps, civ_address=0x94):
        """Run commands (or click '#id'); returns the popups and the button's text."""

        async def go():
            app = RigtopApp(rig=connect(radio, civ_address), sinks=[])
            said = []
            app.notify = lambda text, **kw: said.append(text)
            async with app.run_test(size=(120, 40)) as pilot:
                for step in steps:
                    if step.startswith("#"):
                        app.query_one(step, Button).press()
                    else:
                        app.execute_command(step)
                    await pilot.pause()
                buttons = app.query("#fil-btn")
                return said, str(buttons.first(Button).label) if buttons else None

        return asyncio.run(go())

    return _run


class TestCommands:
    def test_fil(self, run):
        radio = Radio()
        assert run(radio, "fil 3") == (["FIL3, 1800 Hz"], "FIL3 1800")
        assert radio.number == 3

    def test_width_changes_only_the_filter_in_use(self, run):
        radio = Radio(mode=CW)
        assert run(radio, "width 500") == (["FIL2, 500 Hz"], "FIL2 500")
        assert radio.steps == {1: 0x34, 2: 0x09, 3: 0x22}
        assert radio.mode == CW

    def test_shows_what_the_radio_chose(self, run):
        assert run(Radio(), "width 2449")[0] == ["FIL2, 2400 Hz"]

    @pytest.mark.parametrize("command", ["fil", "width"])
    def test_without_a_value_only_reads(self, run, command):
        radio = Radio()
        assert run(radio, command)[0] == ["FIL2, 2400 Hz"]
        assert radio.sets == []

    @pytest.mark.parametrize("ptt", ["1", "?"])
    @pytest.mark.parametrize("command", ["fil 1", "width 500", "#fil-btn"])
    def test_nothing_is_sent_unless_receiving(self, run, command, ptt):
        radio = Radio()
        radio.ptt = ptt
        said, _ = run(radio, command)
        assert said[0].startswith("Not changed")
        assert radio.sets == []

    @pytest.mark.parametrize(
        ("mode", "command", "said"),
        [
            (USB, "width 3700", "50 to 3600 Hz"),
            (USB, "width 49", "50 to 3600 Hz"),
            (RTTY, "width 2800", "50 to 2700 Hz"),
            (AM, "width 100", "200 to 10000 Hz"),
            (FM, "width 7000", "fixed"),
            (WFM, "width 7000", "fixed"),
            (USB, "width wide", "Usage: width [<Hz>]"),
            (USB, "width -500", "Usage: width [<Hz>]"),
            (USB, "fil 4", "Usage: fil [1|2|3]"),
        ],
    )
    def test_impossible_values_are_explained(self, run, mode, command, said):
        radio = Radio(mode=mode)
        assert said in run(radio, command)[0][0]
        assert radio.sets == []

    def test_a_refusal_is_told_with_what_still_applies(self, run):
        radio = Radio()
        radio.refuse = True
        assert run(radio, "fil 1")[0] == ["The radio refused. Still FIL2, 2400 Hz"]

    def test_button_steps_through_all_three(self, run):
        radio = Radio()
        run(radio, "fil", "#fil-btn", "#fil-btn")
        assert radio.sets == ["2600010003", "2600010001"]

    def test_other_radios(self, run):
        radio = Radio()
        radio_said, button = run(radio, "fil 1", civ_address=None)
        assert "IC-7300 or IC-705" in radio_said[0]
        assert button is None

    def test_bad_width_after_mode_is_explained(self, run):
        assert run(Radio(), "mode USB wide")[0] == ["Usage: mode <MODE> [<width Hz>]"]


def test_other_radios_set_the_width_through_hamlib():
    rig = MagicMock(civ_address=None)
    rig.get_mode_and_passband.return_value = ("CW", 2400)
    rig.get_ptt.return_value = False
    app = RigtopApp(rig=rig, sinks=[])
    app.notify = MagicMock()
    app.execute_command("width 500")
    rig.set_mode.assert_called_once_with("CW", 500)


class TestPoll:
    @pytest.fixture
    def app(self, monkeypatch):
        self.now = 100.0
        monkeypatch.setattr(tui._time, "monotonic", lambda: self.now)
        rig = MagicMock(civ_address=0x94)
        rig.get_filter.return_value = IcomFilter(USB, 0, 2)
        app = RigtopApp(rig=rig, sinks=[])
        app._ctrl_poll_n = 1
        return app

    def test_reads_again_only_when_something_changed(self, app):
        app._poll_filter(app._rig, ("USB", 2400))
        app._poll_filter(app._rig, ("USB", 2400))
        assert app._rig.get_filter.call_count == 1
        app._poll_filter(app._rig, ("USB", 1800))
        assert app._rig.get_filter.call_count == 2
        assert app._fil == 2

    def test_a_silent_radio_is_left_alone_for_a_minute(self, app):
        app._rig.get_filter.return_value = None
        for _ in range(5):
            app._poll_filter(app._rig, ("USB", 2400))
        assert app._rig.get_filter.call_count == 3
        self.now += 61
        app._poll_filter(app._rig, ("USB", 2400))
        assert app._rig.get_filter.call_count == 4


def test_the_button_leaves_room_for_the_frequency(connect, monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)

    async def go():
        app = RigtopApp(rig=connect(Radio()), sinks=[])
        async with app.run_test(size=(120, 40)) as pilot:
            app.execute_command("fil 1")
            await pilot.pause()
            panel = app.query_one(RigCommandPanel)
            parts = {str(w.id): w.region for w in panel.query("Button, #freq-lbl")}
            return panel.content_region, parts

    area, parts = asyncio.run(go())
    assert [name for name, region in parts.items() if not area.contains_region(region)] == []
    assert parts["fil-btn"].width >= len("FIL1 3000")
    assert parts["freq-lbl"].width >= len("144.800000 MHz")
