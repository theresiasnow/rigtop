"""The GPS source line and picker in the real (headless) Textual app, against a fake aprsd."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from rigtop.sinks.position_picker import PositionLine, PositionPicker
from rigtop.sinks.tui import RigtopApp
from rigtop.sources.aprsd_position import AprsdPosition, put_selection
from tests.fake_aprsd_position import TOKEN, FakePositionAprsd


@pytest.fixture(autouse=True)
def stub_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


@pytest.fixture
def aprsd():
    with FakePositionAprsd() as srv:
        yield srv


class Recorder:
    """Wraps the real PUT and notes which thread ran it."""

    def __init__(self) -> None:
        self.threads: list[int] = []

    def __call__(self, *a, **k):
        self.threads.append(threading.get_ident())
        return put_selection(*a, **k)


async def until(pilot, cond, tries=100):
    for _ in range(tries):
        if cond():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition not reached")


def run(client, scenario):
    async def go():
        app = RigtopApp(rig=None, sinks=[], aprsd_position=client)
        app.notify = MagicMock()
        async with app.run_test() as pilot:
            return await scenario(app, pilot)

    return asyncio.run(go())


NOTE = "pinned source 'x' no longer configured; reverted to auto"


def polled(srv, **kw) -> AprsdPosition:
    c = AprsdPosition(srv.url, TOKEN, **kw)
    c.poll_once()
    return c


class TestLine:
    def test_no_aprsd_means_no_line_and_the_key_explains(self):
        async def scenario(app, pilot):
            assert len(app.query(PositionLine)) == 0
            await pilot.press("f2")
            return app.notify.call_args

        call = run(None, scenario)
        assert "enable [aprsd]" in call.args[0]

    def test_active_source_is_shown(self, aprsd):
        async def scenario(app, pilot):
            line = app.query_one(PositionLine)
            line.refresh_line()
            return line.render().plain

        text = run(polled(aprsd), scenario)
        assert "GPS source: tbeam · fix" in text and "JO99bc" in text and "[F2]" in text

    def test_old_aprsd_line_and_key_say_why(self, aprsd):
        aprsd.capabilities = ["messages"]

        async def scenario(app, pilot):
            app.query_one(PositionLine).refresh_line()
            text = app.query_one(PositionLine).render().plain
            await pilot.press("f2")
            assert not isinstance(app.screen, PositionPicker)
            return text, app.notify.call_args

        text, call = run(polled(aprsd), scenario)
        assert "unavailable" in text and "[F2]" not in text
        assert "no position capability" in call.args[0]

    def test_position_without_selection_is_read_only(self, aprsd):
        aprsd.capabilities = ["messages", "position"]

        async def scenario(app, pilot):
            await pilot.press("f2")
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        opened, call = run(polled(aprsd), scenario)
        assert not opened and "cannot switch sources (upgrade aprsd)" in call.args[0]


class TestPicker:
    def test_lists_auto_and_every_provider(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            assert isinstance(app.screen, PositionPicker)
            opts = app.screen.query_one("OptionList")
            return [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)]

        rows = run(polled(aprsd), scenario)
        assert len(rows) == 4
        assert rows[0].startswith("● Auto")
        assert "tbeam" in rows[1] and "nmea-tcp" in rows[1]
        assert "lilygo" in rows[2] and "stale" in rows[2]
        assert "fixed" in rows[3] and "static" in rows[3]

    def test_pinning_sends_the_put_off_the_ui_thread_and_closes(self, aprsd):
        rec = Recorder()
        client = polled(aprsd, put=rec)

        async def scenario(app, pilot):
            ui = threading.get_ident()
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down", "enter")  # Auto, tbeam, lilygo
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))
            return ui

        ui = run(client, scenario)
        assert aprsd.puts() == [{"mode": "pinned", "source": "lilygo"}]
        assert rec.threads and ui not in rec.threads
        assert client.view().status.selection.pinned == "lilygo"

    def test_pinned_source_without_a_fix_is_shown_honestly(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))
            line = app.query_one(PositionLine)
            line.refresh_line()
            return line.render().plain

        assert "pinned: lilygo, no fix" in run(client, scenario)

    def test_auto_entry(self, aprsd):
        aprsd.apply({"mode": "pinned", "source": "tbeam"})
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("enter")  # the first entry is Auto
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))

        run(client, scenario)
        assert aprsd.puts() == [{"mode": "auto"}]

    def test_a_failed_put_shows_aprsd_text_and_stays_open(self, aprsd):
        aprsd.put_status, aprsd.put_code = 422, "invalid_request"
        aprsd.put_message = "source is disabled"
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "enter")
            await until(pilot, lambda: app.notify.called)
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        still_open, call = run(client, scenario)
        assert still_open
        assert call.args[0] == "Not changed: invalid_request: source is disabled"
        assert call.kwargs["severity"] == "error" and call.kwargs["markup"] is False
        assert client.view().status.selection.mode == "auto"

    def test_a_503_shows_aprsds_text_and_the_picker_follows_get(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            aprsd.put_status, aprsd.put_code = 503, "storage_unavailable"
            aprsd.put_message = "the selection could not be saved; nothing changed"
            aprsd.apply({"mode": "pinned", "source": "tbeam"})  # moved on behind our back
            await pilot.press("down", "down", "enter")  # try to pin lilygo
            await until(pilot, lambda: app.notify.called)
            await until(pilot, lambda: client.view().status.selection.pinned == "tbeam")
            opts = app.screen.query_one("OptionList")
            await until(pilot, lambda: "pinned" in str(opts.get_option("tbeam").prompt))
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        still_open, call = run(client, scenario)
        assert still_open
        assert call.args[0] == (
            "Not changed: storage_unavailable: the selection could not be saved; nothing changed"
        )
        assert call.kwargs["severity"] == "error" and call.kwargs["markup"] is False

    def test_the_note_is_shown_in_the_picker_and_hidden_without_one(self, aprsd):
        aprsd.note = NOTE
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            note = app.screen.query_one("#gps-note")
            shown = (note.display, note.render().plain)
            aprsd.note = None
            client.poll_once()
            await until(pilot, lambda: not note.display)
            return shown

        display, text = run(client, scenario)
        assert display and text == f"aprsd: {NOTE}"

    def test_picker_without_a_note_has_no_note_line(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            return app.screen.query_one("#gps-note").display

        assert run(polled(aprsd), scenario) is False

    def test_reorder_with_d_and_u_in_auto(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "d")  # tbeam down
            await until(pilot, lambda: len(aprsd.puts()) == 1)
            await until(pilot, lambda: client.view().status.selection.preference[0] == "lilygo")
            await pilot.pause(0.2)
            assert isinstance(app.screen, PositionPicker)  # reorder keeps the picker open

        run(client, scenario)
        assert aprsd.puts() == [
            {"mode": "auto", "preference": ["lilygo", "tbeam", "fixed"]},
        ]

    def test_reorder_is_refused_while_pinned(self, aprsd):
        aprsd.apply({"mode": "pinned", "source": "tbeam"})
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "d")
            await pilot.pause(0.2)
            return app.notify.call_args

        call = run(client, scenario)
        assert aprsd.puts() == []
        assert "Choose Auto first" in call.args[0]

    def test_escape_closes(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
            return isinstance(app.screen, PositionPicker)

        assert run(polled(aprsd), scenario) is False

    def test_gps_command_opens_the_picker(self, aprsd):
        async def scenario(app, pilot):
            app.execute_command("gps")
            await pilot.pause()
            return isinstance(app.screen, PositionPicker)

        assert run(polled(aprsd), scenario) is True
