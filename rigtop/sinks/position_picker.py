"""TUI pieces for the own-position source: a one-line status and a picker (aprsd-backed).

The functions at the top are pure (view in, text out) so the console mode and the tests use
the same wording. Coordinates never appear here: the view does not carry them.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, ClassVar

from loguru import logger
from rich.text import Text
from textual.binding import Binding
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

if TYPE_CHECKING:
    from textual.app import App, ComposeResult

    from rigtop.sources.aprsd_position import AprsdPosition, PositionView, SelectResult
    from rigtop.sources.aprsd_rigfix import RigFixPoster

PICKER_KEY = "f2"
LABEL = "aprsd GPS:"  # what the status line is called: it is aprsd's own position, not rigtop's
AUTO_ID = "auto"  # option id of the Auto row; provider rows are "p0", "p1", ... (never a name)
_UNAVAILABLE_HINT = "selection unavailable"


def format_age(seconds: float | None, *, static: bool = False) -> str:
    """Age as 12s / 3m / 2h. A static source has no age (aprsd sends null): "fixed"."""
    if seconds is None:
        return "fixed" if static else "?"
    s = int(seconds)
    if s < 120:
        return f"{s}s"
    if s < 7200:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def _elapsed(view: PositionView, now: float | None) -> float:
    if view.fetched_at is None:
        return 0.0
    return max(0.0, (time.monotonic() if now is None else now) - view.fetched_at)


def position_line(view: PositionView, now: float | None = None) -> str:
    """One line for the active own-position source. "" until the first poll has finished."""
    if not view.polled:
        return ""
    st = view.status
    if st is None:
        if view.available:
            return f"{LABEL} none"
        return f"{LABEL} unavailable ({view.reason or 'aprsd not reachable'})"
    if view.error:
        # The last reading is history, not a fix: never show it as the current position.
        last = st.selected or "no position"
        ago = format_age(_elapsed(view, now))
        return f"{LABEL} unknown (aprsd not answering; last: {last}, {ago} ago)"
    age = None if st.age_s is None else st.age_s + _elapsed(view, now)
    sel = st.selection
    if st.selected is not None and st.fix_state in ("fix", "static"):
        name = f"{st.selected} (pinned)" if sel.mode == "pinned" else st.selected
        if st.fix_state == "static":
            parts = [name, format_age(age, static=True)]
        else:
            parts = [name, st.fix_state, format_age(age)]
        if st.locator:
            parts.append(st.locator)
        return f"{LABEL} " + " · ".join(parts)
    if sel.mode == "pinned":
        # Pinned means only that source: no fallback, and no fix is shown as no fix.
        return f"{LABEL} pinned: {sel.pinned or st.selected or '?'}, no fix"
    return f"{LABEL} no position"


def console_update(view: PositionView, now: float | None = None) -> tuple[tuple, str]:
    """(change key, line) for console mode: the line is printed when the key changes.

    The key leaves the age out, so a source that merely gets older does not print again; it
    carries everything else that is on the line, plus aprsd's note.
    """
    line = position_line(view, now)
    st = view.status
    note = st.selection.note if st is not None else None
    if st is None:
        key: tuple = ("none", view.polled, view.available, view.reason, bool(view.error))
    else:
        sel = st.selection
        key = (
            st.selected,
            st.fix_state,
            sel.mode,
            sel.pinned,
            st.locator,
            note,
            bool(view.error),
        )
    return key, (f"{line} · aprsd: {note}" if line and note else line)


def console_line(view: PositionView, now: float | None = None) -> str:
    """The console-mode one-liner: the status line plus aprsd's note."""
    return console_update(view, now)[1]


def provider_label(
    p, *, selected: bool, pinned: bool, extra: float = 0.0, unknown: bool = False
) -> str:
    """One picker row. *extra* is the time since the reading was taken; *unknown* (aprsd is not
    answering) shows the state and age as unknown instead of as they were."""
    mark = ("● pinned " if pinned else "● active ") if selected else "  "
    static = p.type == "static"
    if unknown:
        state, age = "unknown", "fixed" if static else "?"
    else:
        state = p.state
        age = format_age(None if p.age_s is None else p.age_s + extra, static=static)
    return f"{mark}{p.name:<16} {p.type:<9} {state:<12} {age:>5}"


def picker_options(view: PositionView, now: float | None = None) -> list[tuple[str, str]]:
    """(option id, label) rows for the picker: Auto first, then every provider.

    Ids are positions ("p0", ...), so a provider's name can never collide with the Auto row;
    `picker_names` maps them back.
    """
    st = view.status
    if st is None:
        return []
    pinned = st.selection.mode == "pinned"
    outage = bool(view.error)
    extra = _elapsed(view, now)
    auto_mark = "  " if pinned else "● "
    rows = [(AUTO_ID, f"{auto_mark}Auto (best source in preference order)")]
    for i, p in enumerate(ordered_providers(view)):
        is_sel = st.selection.pinned == p.name if pinned else st.selected == p.name and not outage
        label = provider_label(p, selected=is_sel, pinned=pinned, extra=extra, unknown=outage)
        rows.append((f"p{i}", label))
    return rows


def picker_names(view: PositionView) -> dict[str, str]:
    """Option id -> provider name, for the rows `picker_options` builds from the same view."""
    return {f"p{i}": p.name for i, p in enumerate(ordered_providers(view))}


def ordered_providers(view: PositionView):
    """Providers in the preference order aprsd reported, the rest in its own order."""
    st = view.status
    if st is None:
        return []
    by_name = {p.name: p for p in st.providers}
    listed = set(st.selection.preference)
    first = [by_name[n] for n in st.selection.preference if n in by_name]
    return first + [p for p in st.providers if p.name not in listed]


def moved(order: list[str], name: str, delta: int) -> list[str] | None:
    """*order* with *name* shifted by *delta* places, or None if it cannot move that way."""
    if name not in order:
        return None
    i = order.index(name)
    j = i + delta
    if not 0 <= j < len(order):
        return None
    out = list(order)
    out[i], out[j] = out[j], out[i]
    return out


def unavailable_reason(client: AprsdPosition | None) -> str:
    """Why the picker cannot open ("" when it can)."""
    if client is None:
        return "GPS source: enable [aprsd] with a usable token to choose a source"
    view = client.view()
    if not view.polled:
        return "GPS source: waiting for aprsd…"
    if view.error and view.status is None:
        return f"GPS source: aprsd unreachable ({view.error})"
    if view.error:
        return "GPS source: aprsd not answering"
    if not view.available:
        return f"GPS source: {view.reason or 'unavailable'}"
    if not view.can_select:
        return f"GPS source: {view.reason or _UNAVAILABLE_HINT}"
    return ""


class PositionLine(Static):
    """One line under the station panel: the active own-position source."""

    HEIGHT = 1
    HEIGHT_WITH_POSTER = 2

    class Clicked(Message):
        """The line was clicked: the app opens the picker (a widget cannot await an action)."""

    def __init__(self, client: AprsdPosition, poster: RigFixPoster | None = None, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._client = client
        self._poster = poster  # posts the rig's fix to aprsd (opt-in); its state is one more line
        # A fixed, known height (never `auto`: a long line must not push StationPanel's rows out
        # of the 12-row top row): the source line, plus the post-state line with a poster.
        self.styles.height = self.HEIGHT_WITH_POSTER if poster is not None else self.HEIGHT

    def on_mount(self) -> None:
        self.set_interval(1.0, self.refresh_line)
        self.refresh_line()

    def refresh_line(self) -> None:
        view = self._client.view()
        text = position_line(view) or f"{LABEL} waiting for aprsd…"
        out = Text(" ")
        style = "yellow" if "no position" in text or "no fix" in text or view.error else "green"
        if not view.polled or (not view.available and view.status is None):
            style = "dim"
        out.append(text, style=style)
        if view.can_select:
            out.append(f"  [{PICKER_KEY.upper()}]", style="dim")
        if self._poster is not None:
            fix = self._poster.view()
            out.append(
                f"\n {fix.text}", style="dim" if fix.state in ("waiting", "posting") else "yellow"
            )
        self.update(out)

    def on_click(self) -> None:
        self.post_message(self.Clicked())


class PositionPicker(ModalScreen[None]):
    """Choose Auto or pin one source; u/d reorder the preference while in Auto."""

    DEFAULT_CSS = """
    PositionPicker { align: center middle; }
    PositionPicker > Static#gps-title { width: 70; padding: 0 1; background: $panel; }
    PositionPicker > Static#gps-error { width: 70; padding: 0 1; background: $panel; }
    PositionPicker > Static#gps-note { width: 70; padding: 0 1; background: $panel; }
    PositionPicker > OptionList { width: 70; height: auto; max-height: 16; }
    PositionPicker > Static#gps-hint { width: 70; padding: 0 1; background: $panel; }
    """
    BINDINGS: ClassVar[list] = [
        Binding("escape", "close", "Close"),
        Binding("u", "move(-1)", "Move up", show=False),
        Binding("d", "move(1)", "Move down", show=False),
    ]

    def __init__(self, client: AprsdPosition) -> None:
        super().__init__()
        self._client = client
        self._shown: list[tuple[str, str]] = []
        self._names: dict[str, str] = {}  # option id -> provider name, as last shown
        self._busy = False  # a PUT is in flight: u/d/Enter wait for its answer

    def compose(self) -> ComposeResult:
        yield Static("GPS source", id="gps-title")
        yield Static("", id="gps-error")
        yield Static("", id="gps-note")
        yield OptionList(id="gps-options")
        yield Static(
            "Enter: choose · u/d: move up/down in Auto · Esc: close",
            id="gps-hint",
        )

    def on_mount(self) -> None:
        self.set_interval(1.0, self._refill)
        self._refill(first=True)
        self.query_one(OptionList).focus()

    def _show_note(self, view: PositionView) -> None:
        note = view.status.selection.note if view.status is not None else None
        widget = self.query_one("#gps-note", Static)
        # Plain Text, never markup: the note is aprsd's own words.
        widget.update(Text(f"aprsd: {note}", style="yellow") if note else "")
        widget.display = bool(note)

    def _show_error(self, view: PositionView) -> None:
        widget = self.query_one("#gps-error", Static)
        widget.update(Text(f"aprsd not answering: {view.error}", style="red") if view.error else "")
        widget.display = bool(view.error)

    def _current_row(self, view: PositionView, ids: list[str]) -> int:
        """Index of the row that is the current choice: the pinned source, else Auto."""
        st = view.status
        if st is not None and st.selection.mode == "pinned":
            names = picker_names(view)
            for i, oid in enumerate(ids):
                if names.get(oid) == st.selection.pinned:
                    return i
        return 0

    def _refill(self, first: bool = False) -> None:
        view = self._client.view()
        self._show_note(view)
        self._show_error(view)
        rows = picker_options(view)
        if rows == self._shown:
            return
        opts = self.query_one(OptionList)
        hl = opts.highlighted_option
        keep = None  # the highlighted source by name (Auto: None), not by position
        if hl is not None and hl.id != AUTO_ID:
            keep = self._names.get(hl.id or "")
        previous = opts.highlighted or 0
        opts.clear_options()
        opts.add_options([Option(Text(label), id=oid) for oid, label in rows])
        self._shown = rows
        self._names = picker_names(view)
        ids = [oid for oid, _ in rows]
        if not ids:
            return
        if first:
            opts.highlighted = self._current_row(view, ids)
            return
        by_name = {name: oid for oid, name in self._names.items()}
        if hl is not None and hl.id == AUTO_ID:
            opts.highlighted = 0
        elif keep in by_name:
            opts.highlighted = ids.index(by_name[keep])
        else:
            opts.highlighted = min(previous, len(ids) - 1)

    def action_close(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if self._busy:
            return
        oid = event.option.id
        if oid == AUTO_ID:
            self._apply("auto", None)
        elif oid in self._names:
            self._apply("pin", self._names[oid])

    def action_move(self, delta: int) -> None:
        if self._busy:
            return
        view = self._client.view()
        st = view.status
        hl = self.query_one(OptionList).highlighted_option
        if st is None or hl is None or hl.id not in self._names:
            return
        if st.selection.mode != "auto":
            self.app.notify("Choose Auto first: pinned means only that source", severity="warning")
            return
        order = [p.name for p in ordered_providers(view)]
        new = moved(order, self._names[hl.id], delta)
        if new is not None:
            self._apply("order", new)

    def _apply(self, kind: str, arg) -> None:
        """Send one change. The PUT waits for aprsd, so it runs on a worker owned by the *app*:
        the answer is still announced if the picker was closed in the meantime."""
        if self._busy:
            return
        # Imported here: aprsd_position -> aprsd -> sinks.tui -> this module, at import time.
        from rigtop.sources.aprsd_position import SELECT_UNKNOWN_TEXT, SelectResult

        self._busy = True
        app, client = self.app, self._client

        def work() -> None:
            try:
                if kind == "pin":
                    result = client.select_pinned(arg)
                else:  # "auto" (arg None) or "order" (a new preference list, which means Auto)
                    result = client.select_auto(arg)
            except Exception as e:  # last resort: no coordinates are in scope here
                logger.warning("aprsd selection worker failed ({})", type(e).__name__)
                result = SelectResult(False, SELECT_UNKNOWN_TEXT)
            try:
                app.call_from_thread(self._done, app, kind, arg, result)
            except Exception as e:  # the app is already gone
                logger.debug("aprsd selection answer dropped ({})", type(e).__name__)

        app.run_worker(
            work, name="gps-select", group="gps-select", thread=True, exit_on_error=False
        )

    def _done(self, app: App, kind: str, arg, result: SelectResult) -> None:
        self._busy = False
        if result.ok and kind == "pin" and result.fix_state == "none":
            app.notify(
                f"Pinned {arg}: no fix yet, aprsd has no position until it reports one",
                title="GPS source",
                severity="warning",
                markup=False,
            )
        else:
            app.notify(
                result.text,
                title="GPS source",
                severity="information" if result.ok else "error",
                markup=False,  # the text can carry aprsd's own words
            )
        if self not in app.screen_stack:
            return  # closed before the answer came: the notification was all that was left
        if result.ok and kind != "order":
            self.dismiss(None)
        else:
            self._refill()
