"""The GPS source line and picker in the real (headless) Textual app, against a fake aprsd."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from rigtop.sinks.position_picker import PICKER_KEY, PositionLine, PositionPicker
from rigtop.sinks.tui import RigtopApp
from rigtop.sources.aprsd_position import AprsdPosition, put_selection
from tests.fake_aprsd_position import TOKEN, FakePositionAprsd, provider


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
        assert "aprsd GPS: tbeam · fix" in text and "JO99bc" in text and "[F2]" in text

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
        assert "no position source configured" in call.args[0]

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
            await pilot.press("up")  # opens on the pinned source (tbeam); Auto is above it
            await pilot.press("enter")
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
        client.start()  # its poller thread re-reads aprsd after the refused change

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
            await until(pilot, lambda: "pinned" in str(opts.get_option("p0").prompt))
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        try:
            still_open, call = run(client, scenario)
        finally:
            client.stop(wait=2)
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


class TestClickAndKeys:
    def test_clicking_the_gps_line_opens_the_picker(self, aprsd):
        async def scenario(app, pilot):
            assert not isinstance(app.screen, PositionPicker)
            await pilot.click("#gps-source")
            await until(pilot, lambda: isinstance(app.screen, PositionPicker))

        run(polled(aprsd), scenario)

    def test_clicking_the_line_of_an_aprsd_that_cannot_switch_explains_why(self, aprsd):
        aprsd.capabilities = ["messages", "position"]

        async def scenario(app, pilot):
            await pilot.click("#gps-source")
            await until(pilot, lambda: app.notify.called)
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        opened, call = run(polled(aprsd), scenario)
        assert not opened and "cannot switch sources" in call.args[0]

    def test_the_binding_comes_from_the_one_picker_key(self):
        binding = next(b for b in RigtopApp.BINDINGS if b.action == "gps_picker")
        assert binding.key == PICKER_KEY

    def test_colon_gps_enter_opens_the_picker(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("colon", "g", "p", "s", "enter")
            await until(pilot, lambda: isinstance(app.screen, PositionPicker))

        run(polled(aprsd), scenario)

    def test_colon_and_f2_inside_the_open_picker_neither_stack_nor_crash(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("f2")
            await until(pilot, lambda: isinstance(app.screen, PositionPicker))
            await pilot.press("colon", "f2", "f2")
            await pilot.pause(0.2)
            pickers = [s for s in app.screen_stack if isinstance(s, PositionPicker)]
            return len(pickers), isinstance(app.screen, PositionPicker), app.is_running

        count, active, running = run(polled(aprsd), scenario)
        assert (count, active, running) == (1, True, True)

    def test_the_command_gps_inside_the_open_picker_does_not_stack_either(self, aprsd):
        async def scenario(app, pilot):
            await pilot.press("f2")
            await until(pilot, lambda: isinstance(app.screen, PositionPicker))
            app.execute_command(":gps")
            await pilot.pause(0.1)
            return len([s for s in app.screen_stack if isinstance(s, PositionPicker)])

        assert run(polled(aprsd), scenario) == 1


class TestSerialisedChanges:
    def test_u_or_d_pressed_again_while_a_put_is_in_flight_is_ignored(self, aprsd):
        aprsd.delay = 0.4
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "d", "d", "d")  # three moves, one answer outstanding
            await until(pilot, lambda: app.notify.called)
            await pilot.pause(0.2)
            assert len(aprsd.puts()) == 1
            await pilot.press("d")  # the answer is in: the next move builds on the new order
            await until(pilot, lambda: len(aprsd.puts()) == 2)

        run(client, scenario)
        first, second = aprsd.puts()
        assert first == {"mode": "auto", "preference": ["lilygo", "tbeam", "fixed"]}
        assert second == {"mode": "auto", "preference": ["lilygo", "fixed", "tbeam"]}

    def test_enter_while_a_put_is_in_flight_is_ignored(self, aprsd):
        aprsd.delay = 0.4
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "enter", "enter", "up", "enter")
            await until(pilot, lambda: app.notify.called)
            await pilot.pause(0.2)

        run(client, scenario)
        assert aprsd.puts() == [{"mode": "pinned", "source": "tbeam"}]

    def test_closing_before_the_answer_still_announces_it(self, aprsd):
        aprsd.delay = 0.4
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "enter")
            await pilot.press("escape")
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))
            assert not app.notify.called  # the answer is not in yet
            await until(pilot, lambda: app.notify.called)
            await pilot.pause(0.1)
            return app.notify.call_args, app.is_running, isinstance(app.screen, PositionPicker)

        call, running, picker_back = run(client, scenario)
        assert call.args[0] == "Selection changed" and call.kwargs["severity"] == "information"
        assert running and not picker_back

    def test_closing_before_a_reorder_answer_does_not_touch_the_gone_picker(self, aprsd):
        aprsd.delay = 0.4
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "d")  # a reorder: the answer would refill the picker
            await pilot.press("escape")
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))
            await until(pilot, lambda: app.notify.called)
            await pilot.pause(0.2)
            return app.is_running, isinstance(app.screen, PositionPicker)

        running, picker_back = run(client, scenario)  # run_test re-raises an app crash
        assert running and not picker_back
        assert aprsd.puts() == [{"mode": "auto", "preference": ["lilygo", "tbeam", "fixed"]}]

    def test_the_change_in_flight_belongs_to_the_app_and_survives_closing_the_picker(self, aprsd):
        aprsd.delay = 0.4
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "enter")
            await until(pilot, lambda: any(w.group == "gps-select" for w in app.workers))
            await pilot.press("escape")
            await until(pilot, lambda: not isinstance(app.screen, PositionPicker))
            (worker,) = [w for w in app.workers if w.group == "gps-select"]
            cancelled = worker.is_cancelled  # a picker-owned worker dies with the picker
            await until(pilot, lambda: app.notify.called)
            return worker.node is app, cancelled

        owned_by_app, cancelled = run(client, scenario)
        assert owned_by_app and not cancelled

    def test_a_worker_that_fails_unexpectedly_is_reported_and_frees_the_picker(
        self, aprsd, monkeypatch
    ):
        client = polled(aprsd)
        monkeypatch.setattr(
            client, "select_pinned", lambda name: (_ for _ in ()).throw(RuntimeError("bug"))
        )

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down", "enter")
            await until(pilot, lambda: app.notify.called)
            await pilot.pause(0.1)
            assert isinstance(app.screen, PositionPicker)
            assert not app.screen._busy
            return app.notify.call_args

        call = run(client, scenario)
        assert call.args[0] == "aprsd client error: the selection may have been applied"
        assert call.kwargs["severity"] == "error"


class TestOpensOnTheCurrentChoice:
    @pytest.mark.parametrize(
        ("pinned", "expected"), [(None, "auto"), ("tbeam", "p0"), ("lilygo", "p1"), ("fixed", "p2")]
    )
    def test_the_highlight_starts_on_the_pinned_row_or_auto(self, aprsd, pinned, expected):
        if pinned:
            aprsd.apply({"mode": "pinned", "source": pinned})

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            return app.screen.query_one("OptionList").highlighted_option.id

        assert run(polled(aprsd), scenario) == expected

    def test_a_pinned_source_that_is_gone_falls_back_to_the_first_row(self, aprsd):
        aprsd.position_body = {
            "selected": None,
            "fix_state": "none",
            "selection": {"mode": "pinned", "pinned": "ghost", "preference": ["tbeam"]},
            "providers": [provider("tbeam")],
        }

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            return app.screen.query_one("OptionList").highlighted

        assert run(polled(aprsd), scenario) == 0

    def test_a_refresh_keeps_the_highlight_on_the_same_source(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down")  # lilygo
            aprsd.apply({"mode": "auto", "preference": ["fixed", "tbeam", "lilygo"]})
            client.poll_once()  # lilygo was p1, is p2 now: the highlight must follow the name
            await pilot.pause(1.3)
            opts = app.screen.query_one("OptionList")
            return opts.highlighted_option.id, str(opts.highlighted_option.prompt)

        oid, label = run(client, scenario)
        assert oid == "p2" and "lilygo" in label


class TestPinWithoutAFix:
    def test_a_pin_on_a_source_without_a_fix_warns(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down", "enter")  # lilygo is stale
            await until(pilot, lambda: app.notify.called)
            return app.notify.call_args

        call = run(client, scenario)
        assert (
            call.args[0] == "Pinned lilygo: no fix yet, aprsd has no position until it reports one"
        )
        assert call.kwargs["severity"] == "warning" and call.kwargs["markup"] is False

    def test_a_pin_on_a_source_with_a_fix_is_a_plain_confirmation(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "enter")
            await until(pilot, lambda: app.notify.called)
            return app.notify.call_args

        call = run(client, scenario)
        assert call.args[0] == "Selection changed" and call.kwargs["severity"] == "information"


class TestOutage:
    def test_the_picker_does_not_open_while_aprsd_is_not_answering(self, aprsd):
        client = polled(aprsd)
        aprsd.position_status = 503
        client.poll_once()
        assert client.view().error and client.view().status is not None

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            return isinstance(app.screen, PositionPicker), app.notify.call_args

        opened, call = run(client, scenario)
        assert not opened and "aprsd not answering" in call.args[0]
        assert call.kwargs["severity"] == "warning"

    def test_an_outage_that_starts_while_open_shows_the_error_and_unknown_states(self, aprsd):
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            err = app.screen.query_one("#gps-error")
            before = err.display
            aprsd.position_status = 503
            client.poll_once()
            await until(pilot, lambda: err.display)
            opts = app.screen.query_one("OptionList")
            rows = [str(opts.get_option_at_index(i).prompt) for i in range(opts.option_count)]
            return before, err.render().plain, rows

        before, text, rows = run(client, scenario)
        assert before is False
        assert text.startswith("aprsd not answering:")
        assert all("unknown" in r for r in rows[1:3]) and all("active" not in r for r in rows)

    def test_the_status_line_during_an_outage_has_no_fix_and_no_locator(self, aprsd):
        client = polled(aprsd)
        aprsd.position_status = 503
        client.poll_once()

        async def scenario(app, pilot):
            line = app.query_one(PositionLine)
            line.refresh_line()
            return line.render().plain

        text = run(client, scenario)
        assert "aprsd GPS: unknown (aprsd not answering; last: tbeam" in text
        assert "fix" not in text and "JO99bc" not in text


class TestProviderNamedLikeAnInternalId:
    @pytest.mark.parametrize("name", ["__auto__", "auto", "p0"])
    def test_choosing_such_a_provider_pins_it_and_does_not_mean_auto(self, aprsd, name):
        aprsd.providers.append(provider(name))
        aprsd.preference.append(name)
        aprsd.configured.append(name)
        client = polled(aprsd)

        async def scenario(app, pilot):
            await pilot.press("f2")
            await pilot.pause()
            await pilot.press("down", "down", "down", "down", "enter")  # Auto, 3 sources, name
            await until(pilot, lambda: app.notify.called)

        run(client, scenario)
        assert aprsd.puts() == [{"mode": "pinned", "source": name}]
