"""The radio's clock: startup check and :clock, with a fake radio and simulated time."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from rigtop.config import RigConfig, load_config
from rigtop.rig_clock import RigClock, describe, minutes_off
from rigtop.sinks.tui import RigtopApp
from rigtop.sources.rigctld import ClockUnsupportedError, RigctldSource

CET = timezone(timedelta(hours=1))
START = datetime(2026, 12, 28, 21, 30, 20, tzinfo=CET)


class World:
    """A PC and a radio that share simulated time."""

    def __init__(self):
        self.now = START
        self.radio_error: timedelta | None = timedelta(0)  # None: no valid date
        self.radio_tz = CET
        self.ptt: bool | None = False
        self.sets: list[datetime] = []
        self.said: list[tuple[str, str]] = []
        self.down: list[BaseException] = []  # raised by the next reads, one each
        self.ignores_set = False
        self.running = True
        self.clock = RigClock(
            self,
            lambda severity, text: self.said.append((severity, text)),
            alive=lambda: self.running,
            now=lambda: self.now,
            sleep=self.sleep,
        )

    def sleep(self, seconds):
        self.now += timedelta(seconds=seconds)
        assert self.now - START < timedelta(hours=1), "waits forever"

    def get_ptt(self):
        return self.ptt

    def get_clock(self):
        if self.down:
            raise self.down.pop(0)
        if self.radio_error is None:
            return None
        return (
            (self.now + self.radio_error).astimezone(self.radio_tz).replace(second=0, microsecond=0)
        )

    def set_clock(self, when):
        assert self.ptt is False, "set while transmitting"
        self.sets.append(when)
        if not self.ignores_set:
            self.radio_error, self.radio_tz = when - self.now, when.tzinfo
        return True

    @property
    def last(self):
        return self.said[-1]


@pytest.fixture
def w():
    return World()


class TestStartup:
    def test_a_right_clock_is_left_alone_silently(self, w):
        w.clock.check_at_startup()
        assert (w.sets, w.said) == ([], [])

    @pytest.mark.parametrize("error", [None, timedelta(days=-9000), timedelta(minutes=3)])
    def test_a_wrong_clock_is_set_as_a_minute_starts(self, w, error):
        w.radio_error = error
        w.clock.check_at_startup()
        assert w.sets == [datetime(2026, 12, 28, 21, 31, tzinfo=CET)]
        assert abs(w.radio_error) < timedelta(seconds=1)
        assert w.last == ("information", "Radio clock set to 2026-12-28 21:31 +0100")

    def test_waits_for_a_radio_that_is_switched_on_later(self, w):
        w.radio_error = None
        w.down = [TimeoutError("off"), ConnectionError("gone"), TimeoutError("off")]
        w.clock.check_at_startup()
        assert len(w.sets) == 1

    def test_seconds_around_the_turn_of_the_minute_are_not_an_error(self, w):
        w.now = START.replace(second=58)
        w.radio_error = timedelta(seconds=3)  # already shows the next minute
        w.clock.check_at_startup()
        assert w.sets == []

    def test_a_radio_kept_on_utc_is_left_alone(self, w):
        w.radio_tz = UTC
        w.clock.check_at_startup()
        assert w.sets == []

    def test_local_time_with_a_lost_utc_offset_is_wrong(self, w):
        w.radio_tz = UTC
        w.radio_error = timedelta(hours=1)  # shows 21:30, claims it is UTC
        w.clock.check_at_startup()
        assert len(w.sets) == 1

    def test_a_radio_without_clock_support_is_not_asked_again(self, w):
        w.down = [ClockUnsupportedError()]
        w.clock.check_at_startup()
        assert w.sets == []
        assert w.last[0] == "warning"

    def test_ends_with_the_app(self, w):
        w.running = False
        w.radio_error = None
        w.clock.check_at_startup()
        w.clock.set()
        assert w.sets == []


class TestSet:
    @pytest.mark.parametrize("ptt", [True, None])
    def test_never_unless_receiving(self, w, ptt):
        w.ptt = ptt
        w.clock.set()
        assert w.sets == []
        assert w.last[0] == "error"

    def test_waits_until_tx_ends(self, w):
        w.ptt = True
        sleep = w.sleep

        def sleep_then_rx(seconds):
            sleep(seconds)
            if w.now > START + timedelta(minutes=2):
                w.ptt = False

        w.clock._sleep = sleep_then_rx
        w.clock.set()
        assert w.sets == [datetime(2026, 12, 28, 21, 33, tzinfo=CET)]
        assert w.last[0] == "information"

    def test_accepted_but_not_taken_is_reported(self, w):
        w.radio_error = timedelta(hours=-5)
        w.ignores_set = True
        w.clock.set()
        assert w.last == ("error", "Radio clock NOT set: the radio did not take the new time")

    def test_too_late_in_the_minute_waits_for_the_next(self, w):
        slow = [True]

        def get_ptt():
            if slow:
                slow.pop()
                w.now += timedelta(seconds=4)
            return False

        w.get_ptt = get_ptt
        w.clock.set()
        assert w.sets == [datetime(2026, 12, 28, 21, 32, tzinfo=CET)]

    def test_a_pc_without_the_time_does_not_spread_it(self, w):
        w.now = datetime(1970, 1, 1, tzinfo=UTC)
        w.clock.set()
        assert w.sets == []
        assert w.last[0] == "error"

    def test_a_second_request_while_waiting_is_refused(self, w):
        w.clock._busy.acquire()
        w.clock.set()
        assert w.sets == []


def test_describe():
    assert "agrees" in describe(START, START)
    assert "3 min behind" in describe(START - timedelta(minutes=3), START)
    assert "no valid date" in describe(None, START)
    assert minutes_off(START.replace(second=0) + timedelta(minutes=2), START) == 2


class TestWire:
    @pytest.fixture
    def rig(self, monkeypatch):
        rig = RigctldSource()
        rig.sent = []
        rig.reply = ""
        monkeypatch.setattr(rig, "_send_command", lambda cmd: rig.sent.append(cmd) or rig.reply)
        return rig

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            # Replies of Hamlib 4.7.2, odd seconds included.
            ("2026-12-28T21:31:-0.001+01:00", datetime(2026, 12, 28, 21, 31, tzinfo=CET)),
            (
                "2026-12-28T21:31:00.000-03:30",
                datetime(2026, 12, 28, 21, 31, tzinfo=timezone(-timedelta(hours=3, minutes=30))),
            ),
            ("0000-00-00T00:00:00.000+00:00", None),
            ("2026-13-01T00:00:00.000+00:00", None),
            ("garbage", None),
        ],
    )
    def test_get(self, rig, text, expected):
        rig.reply = f"get_clock:\n{text}\nRPRT 0\n"
        assert rig.get_clock() == expected
        assert rig.sent == ["+\\get_clock"]

    def test_get_errors(self, rig):
        rig.reply = "get_clock:\nRPRT -11\n"
        with pytest.raises(ClockUnsupportedError):
            rig.get_clock()
        rig.reply = "get_clock:\n2026-12-28T21:31:00.000+01:00\nRPRT -5\n"
        with pytest.raises(OSError):
            rig.get_clock()

    def test_set(self, rig):
        rig.reply = "RPRT 0\n"
        assert rig.set_clock(START)
        assert rig.sent == ["+\\set_clock 2026-12-28T21:30+0100"]
        rig.reply = "RPRT -9\n"
        assert not rig.set_clock(START)


class TestTui:
    @pytest.fixture(autouse=True)
    def quiet(self, monkeypatch):
        for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)

    def run(self, *commands, rig, sync):
        async def go():
            app = RigtopApp(rig=rig, sinks=[], rig_config=RigConfig(sync_clock=sync))
            app.notify = MagicMock()
            async with app.run_test() as pilot:
                for c in commands:
                    app.execute_command(c)
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and not app.notify.called:
                    await pilot.pause(0.02)
                return [c.args[0] for c in app.notify.call_args_list]

        return asyncio.run(go())

    def rig(self):
        rig = MagicMock()
        rig.get_clock.side_effect = ClockUnsupportedError
        return rig

    def test_checked_at_startup_only_when_configured(self):
        rig = self.rig()
        assert any("sync_clock" in text for text in self.run(rig=rig, sync=True))
        rig = self.rig()
        self.run(rig=rig, sync=False)
        rig.get_clock.assert_not_called()

    def test_commands(self):
        rig = self.rig()
        assert "no clock" in self.run("clock", rig=rig, sync=False)[0]
        rig.set_clock.assert_not_called()
        assert "Setting it" in self.run("clock set", rig=rig, sync=False)[0]
        assert "Usage" in self.run("clock 12:00", rig=rig, sync=False)[0]
        assert "No CAT" in self.run("clock", rig=None, sync=False)[0]


def test_toml_is_per_rig(tmp_path):
    f = tmp_path / "rigtop.toml"
    f.write_text('[[rig]]\nname = "a"\n[[rig]]\nname = "b"\nsync_clock = true\n', encoding="utf-8")
    assert [r.sync_clock for r in load_config(f).rigs] == [False, True]
