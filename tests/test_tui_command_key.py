"""The ':' key jumps to the command line; a leading ':' in a command is accepted."""

import asyncio
from unittest.mock import MagicMock

import pytest
from textual.content import Content
from textual.screen import ModalScreen
from textual.widgets import Input, Static

from rigtop.config import RigConfig
from rigtop.sinks.tui import CommandSuggester, RigtopApp


@pytest.fixture(autouse=True)
def _no_workers(monkeypatch):
    for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
        monkeypatch.setattr(RigtopApp, worker, lambda self: None)


def _app(*, rig=None) -> RigtopApp:
    return RigtopApp(rig=rig, sinks=[], rig_config=RigConfig())


@pytest.mark.parametrize(("target", "has_rig"), [("#dw-log", False), ("#ctrl-panel", True)])
def test_colon_focuses_the_command_line_from_another_widget(target, has_rig):
    async def scenario() -> tuple[bool, bool]:
        app = _app(rig=MagicMock() if has_rig else None)
        async with app.run_test() as pilot:
            app.query_one(target).focus()
            await pilot.pause()
            started_elsewhere = app.focused is app.query_one(target)
            await pilot.press("colon")
            await pilot.pause()
            return started_elsewhere, app.focused is app.query_one("#cmd-input", Input)

    started_elsewhere, on_command_line = asyncio.run(scenario())
    assert started_elsewhere  # the precondition: focus really was on another widget
    assert on_command_line


def test_the_colon_itself_is_not_typed_into_the_command_line():
    async def scenario() -> str:
        app = _app()
        async with app.run_test() as pilot:
            app.set_focus(None)
            await pilot.press("colon")
            await pilot.pause()
            return app.query_one("#cmd-input", Input).value

    assert asyncio.run(scenario()) == ""


def test_a_colon_typed_inside_a_command_stays_a_colon():
    # Contract test: a focused Input takes printable keys before any App binding (priority ones
    # included), so this guards against an App-level key override, not against the binding.
    async def scenario() -> str:
        app = _app()
        async with app.run_test() as pilot:
            field = app.query_one("#cmd-input", Input)
            field.focus()
            await pilot.press(*"msg A hi", "colon", *"ok")
            await pilot.pause()
            return field.value

    assert asyncio.run(scenario()) == "msg A hi:ok"


def test_the_colon_binding_is_not_a_priority_binding():
    binding = next(b for b in RigtopApp.BINDINGS if b.key == "colon")
    assert binding.priority is False


def test_colon_does_nothing_inside_a_modal_screen():
    # Behaviour pin (a modal such as the GPS picker): Textual does not move focus on the screen
    # hidden behind it, so no guard is needed in action_focus_command.
    class Modal(ModalScreen):
        def compose(self):
            yield Static("modal")

    async def scenario() -> bool:
        app = _app()
        async with app.run_test() as pilot:
            app.set_focus(None)
            await app.push_screen(Modal())
            await pilot.pause()
            await pilot.press("colon")
            await pilot.pause()
            return app.screen_stack[0].focused is None

    assert asyncio.run(scenario())


@pytest.mark.parametrize("raw", ["help", ":help", "  :help  "])
def test_a_leading_colon_is_accepted_in_a_command(raw):
    app = _app()
    app._cmd_help = MagicMock()
    app.execute_command(raw)
    app._cmd_help.assert_called_once()


def test_a_leading_colon_quits_too():
    app = _app()
    app.action_quit = MagicMock()
    app.execute_command(":q")
    app.action_quit.assert_called_once()


def test_a_bare_colon_is_an_empty_command():
    app = _app()
    app.notify = MagicMock()
    app.execute_command(":")
    app.notify.assert_not_called()


def test_only_one_leading_colon_is_removed():
    app = _app()
    app.notify = MagicMock()
    app.execute_command("::help")
    app.notify.assert_called_once()
    assert app.notify.call_args.kwargs["severity"] == "warning"


def test_a_command_with_a_colon_elsewhere_is_not_mangled():
    app = _app()
    app.notify = MagicMock()
    app.execute_command("nosuch:thing")
    app.notify.assert_called_once()
    assert "nosuch:thing" in app.notify.call_args.args[0]
    assert app.notify.call_args.kwargs["severity"] == "warning"


@pytest.mark.parametrize("junk", ["[/x]", "[link=http://x]a", "[bold"])
def test_unknown_command_text_is_not_parsed_as_markup(junk):
    app = _app()
    app.notify = MagicMock()
    app.execute_command(junk)
    message = app.notify.call_args.args[0]
    assert junk in Content.from_markup(message).plain  # renders without a MarkupError


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("ms", "msg"),
        (":ms", ":msg"),
        (":aprs o", ":aprs on"),
        ("aprs o", "aprs on"),
        (":", None),
        (":nosuch", None),
    ],
)
def test_completion_understands_the_optional_leading_colon(typed, expected):
    assert asyncio.run(CommandSuggester().get_suggestion(typed)) == expected


def test_the_help_text_advertises_the_colon_key():
    app = _app()
    app.notify = MagicMock()
    app._cmd_help()
    assert "':'" in app.notify.call_args.args[0]


@pytest.mark.parametrize(
    ("size", "has_rig"),
    [((120, 30), False), ((120, 40), True), ((120, 50), True), ((100, 24), True)],
)
def test_the_command_line_stays_on_screen_when_the_panels_are_taller_than_the_window(size, has_rig):
    # The stack needs about 52 rows with a rig, so a normal 50-row window overflows too.
    async def scenario() -> object:
        app = _app(rig=MagicMock() if has_rig else None)
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            return app.query_one("#cmd-bar").region

    region = asyncio.run(scenario())
    assert region.height > 0
    assert region.y >= 0
    assert region.bottom <= size[1]


@pytest.mark.parametrize("size", [(120, 50), (120, 60)])
def test_the_log_gives_way_to_the_command_line_instead_of_sitting_under_it(size):
    async def scenario() -> tuple[object, object]:
        app = _app(rig=MagicMock())
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            return app.query_one("#dw-log").region, app.query_one("#cmd-bar").region

    log, bar = asyncio.run(scenario())
    assert log.height > 0
    assert log.bottom <= bar.y
