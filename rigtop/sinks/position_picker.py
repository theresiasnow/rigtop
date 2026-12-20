"""TUI pieces for the own-position source: a one-line status and a picker (aprsd-backed).

The functions at the top are pure (view in, text out) so the console mode and the tests use
the same wording. Coordinates never appear here: the view does not carry them.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, ClassVar

from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option

if TYPE_CHECKING:
    from textual.app import ComposeResult

    from rigtop.sources.aprsd_position import AprsdPosition, PositionView

PICKER_KEY = "f2"
_AUTO_ID = "__auto__"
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
            return "GPS source: none"
        return f"GPS source: unavailable ({view.reason or 'aprsd not reachable'})"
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
        line = "GPS source: " + " · ".join(parts)
    elif sel.mode == "pinned":
        # Pinned means only that source: no fallback, and no fix is shown as no fix.
        line = f"GPS source: pinned: {sel.pinned or st.selected or '?'}, no fix"
    else:
        line = "GPS source: no position"
    if view.error:
        line += f" · aprsd not answering, last seen {format_age(_elapsed(view, now))} ago"
    return line


def console_line(view: PositionView, now: float | None = None) -> str:
    """The console-mode one-liner: the status line plus aprsd's note, so a change in either
    prints again."""
    line = position_line(view, now)
    note = view.status.selection.note if view.status is not None else None
    return f"{line} · aprsd: {note}" if line and note else line


def provider_label(p, *, selected: bool, pinned: bool) -> str:
    mark = ("● pinned " if pinned else "● active ") if selected else "  "
    age = format_age(p.age_s, static=p.type == "static")
    return f"{mark}{p.name:<16} {p.type:<9} {p.state:<12} {age:>5}"


def picker_options(view: PositionView) -> list[tuple[str, str]]:
    """(option id, label) rows for the picker: Auto first, then every provider."""
    st = view.status
    if st is None:
        return []
    pinned = st.selection.mode == "pinned"
    auto_mark = "  " if pinned else "● "
    rows = [(_AUTO_ID, f"{auto_mark}Auto (best source in preference order)")]
    for p in ordered_providers(view):
        is_sel = st.selection.pinned == p.name if pinned else st.selected == p.name
        rows.append((p.name, provider_label(p, selected=is_sel, pinned=pinned)))
    return rows


def ordered_providers(view: PositionView):
    """Providers in the preference order aprsd reported, the rest in its own order."""
    st = view.status
    if st is None:
        return []
    by_name = {p.name: p for p in st.providers}
    first = [by_name[n] for n in st.selection.preference if n in by_name]
    return first + [p for p in st.providers if p.name not in st.selection.preference]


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
        return "GPS source: enable [aprsd] in the config to choose a source"
    view = client.view()
    if not view.polled:
        return "GPS source: waiting for aprsd…"
    if view.error and view.status is None:
        return f"GPS source: aprsd unreachable ({view.error})"
    if not view.available:
        return f"GPS source: {view.reason or 'unavailable'}"
    if not view.can_select:
        return f"GPS source: {view.reason or _UNAVAILABLE_HINT}"
    return ""


class PositionLine(Static):
    """One line under the station panel: the active own-position source."""

    def __init__(self, client: AprsdPosition, **kwargs) -> None:
        super().__init__("", **kwargs)
        self._client = client

    def on_mount(self) -> None:
        self.set_interval(1.0, self.refresh_line)
        self.refresh_line()

    def refresh_line(self) -> None:
        view = self._client.view()
        text = position_line(view) or "GPS source: waiting for aprsd…"
        out = Text(" ")
        style = "yellow" if "no position" in text or "no fix" in text or view.error else "green"
        if not view.polled or (not view.available and view.status is None):
            style = "dim"
        out.append(text, style=style)
        if view.can_select:
            out.append(f"  [{PICKER_KEY.upper()}]", style="dim")
        self.update(out)

    def on_click(self) -> None:
        self.app.run_action("gps_picker")


class PositionPicker(ModalScreen[None]):
    """Choose Auto or pin one source; u/d reorder the preference while in Auto."""

    DEFAULT_CSS = """
    PositionPicker { align: center middle; }
    PositionPicker > Static#gps-title { width: 70; padding: 0 1; background: $panel; }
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

    def compose(self) -> ComposeResult:
        yield Static("GPS source", id="gps-title")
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

    def _refill(self, first: bool = False) -> None:
        view = self._client.view()
        self._show_note(view)
        rows = picker_options(view)
        if rows == self._shown:
            return
        opts = self.query_one(OptionList)
        keep = opts.highlighted_option.id if opts.highlighted_option is not None else None
        opts.clear_options()
        opts.add_options([Option(Text(label), id=oid) for oid, label in rows])
        self._shown = rows
        ids = [oid for oid, _ in rows]
        if keep in ids:
            opts.highlighted = ids.index(keep)
        elif first and ids:
            opts.highlighted = 0

    def action_close(self) -> None:
        self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        oid = event.option.id
        if oid == _AUTO_ID:
            self._apply(("auto", None))
        elif oid is not None:
            self._apply(("pin", oid))

    def action_move(self, delta: int) -> None:
        view = self._client.view()
        st = view.status
        opts = self.query_one(OptionList)
        hl = opts.highlighted_option
        if st is None or hl is None or hl.id in (None, _AUTO_ID):
            return
        if st.selection.mode != "auto":
            self.app.notify("Choose Auto first: pinned means only that source", severity="warning")
            return
        order = [p.name for p in ordered_providers(view)]
        new = moved(order, hl.id, delta)
        if new is not None:
            self._apply(("order", new))

    @work(thread=True, exclusive=True, group="gps-select")
    def _apply(self, what) -> None:
        """Runs on a worker thread: the PUT waits for aprsd and must not block the UI."""
        kind, arg = what
        if kind == "pin":
            result = self._client.select_pinned(arg)
        else:  # "auto" (arg None) or "order" (a new preference list, which means Auto)
            result = self._client.select_auto(arg)
        self.app.call_from_thread(self._done, result, kind != "order")

    def _done(self, result, close_on_ok: bool) -> None:
        self.app.notify(
            result.text,
            title="GPS source",
            severity="information" if result.ok else "error",
            markup=False,  # the text can carry aprsd's own words
        )
        if result.ok and close_on_ok:
            self.dismiss(None)
        else:
            self._refill()
