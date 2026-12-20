"""The ':' key jumps to the command line; a leading ':' in a command is accepted."""

import asyncio
from unittest.mock import MagicMock

import pytest
from textual.widgets import Input

from rigtop.config import RigConfig
from rigtop.sinks.tui import RigtopApp


@pytest.fixture(autouse=True)
def _no_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


def _app() -> RigtopApp:
    return RigtopApp(rig=None, sinks=[], rig_config=RigConfig())


def test_colon_focuses_the_command_line_from_another_widget():
    async def scenario() -> tuple[bool, str]:
        app = _app()
        async with app.run_test() as pilot:
            app.set_focus(None)
            await pilot.pause()
            away = app.query_one("#cmd-input", Input).has_focus
            await pilot.press("colon")
            await pilot.pause()
            field = app.query_one("#cmd-input", Input)
            return (not away) and field.has_focus, field.value

    focused, value = asyncio.run(scenario())
    assert focused
    assert value == ""  # the colon only moves focus, it is not typed into the field


def test_a_colon_typed_inside_a_command_stays_a_colon():
    async def scenario() -> str:
        app = _app()
        async with app.run_test() as pilot:
            field = app.query_one("#cmd-input", Input)
            field.focus()
            await pilot.press(*"msg A hi", "colon", *"ok")
            await pilot.pause()
            return field.value

    assert asyncio.run(scenario()) == "msg A hi:ok"


@pytest.mark.parametrize("raw", ["help", ":help", "  :help  "])
def test_a_leading_colon_is_accepted_in_a_command(raw):
    app = _app()
    app._cmd_help = MagicMock()
    app.execute_command(raw)
    app._cmd_help.assert_called_once()


def test_a_command_with_a_colon_elsewhere_is_not_mangled():
    app = _app()
    app.notify = MagicMock()
    app.execute_command("nosuch:thing")
    assert "nosuch:thing" in app.notify.call_args.args[0]
