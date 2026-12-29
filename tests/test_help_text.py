"""What :help and usage hints look like on screen: brackets must not vanish as markup."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from textual.widgets._toast import Toast

from rigtop.sinks.tui import COMMAND_ALIASES, COMMAND_HELP, CommandSuggester, RigtopApp


@pytest.fixture(autouse=True)
def stub_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


def shown(command: str) -> str:
    """The text of the popup that *command* opens, as drawn at 120 x 40."""

    async def go() -> str:
        app = RigtopApp(rig=None, sinks=[])
        async with app.run_test(size=(120, 40), notifications=True) as pilot:
            app.execute_command(command)
            await pilot.pause(0.2)
            toast = app.screen.query_one(Toast)
            assert toast.region.bottom <= 40, "popup does not fit the screen"
            strips = [toast.render_line(y) for y in range(toast.size.height)]
            return " ".join("".join(seg.text for seg in s).strip() for s in strips)

    return " ".join(asyncio.run(go()).split())


def test_help_shows_every_command_and_option():
    text = shown("help")
    assert [entry for entry in COMMAND_HELP.values() if entry not in text] == []


def test_every_command_has_a_hint():
    commands = set(RigtopApp(rig=None, sinks=[])._commands())
    assert commands == COMMAND_HELP.keys() | COMMAND_ALIASES.keys()
    assert commands == CommandSuggester._COMMANDS.keys()


def test_every_command_is_in_the_readme():
    readme = (Path(__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    table = readme.split("## TUI commands")[1].split("\n### ")[0]
    commands = COMMAND_HELP.keys() | COMMAND_ALIASES.keys()
    assert sorted(c for c in commands if f"`:{c}`" not in table) == []


def test_clock_usage_shows_its_option():
    app = RigtopApp(rig=MagicMock(), sinks=[])
    app.notify = MagicMock()
    app._cmd_clock(["12:00"])
    assert app.notify.call_args.args == ("Usage: clock [set]",)
    assert app.notify.call_args.kwargs["markup"] is False
