"""TUI panel with satellite passes and the state of the tracking."""

from datetime import timedelta

from rich.text import Text
from textual.widgets import Static

from rigtop.sat_service import SatRow, SatView
from rigtop.sat_tracker import TrackState

_COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
_MAX_ROWS = 5


def compass(az: float) -> str:
    return _COMPASS[round(az / 45) % 8]


def duration(delta: timedelta) -> str:
    s = max(0, int(delta.total_seconds()))
    if s < 600:
        return f"{s // 60}:{s % 60:02d}"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def _row(row: SatRow, view: SatView) -> Text:
    txt = Text(no_wrap=True, overflow="ellipsis")
    look, p = row.look, row.next_pass
    if look is None:
        txt.append(f"   {row.sat:<8}", style="dim")
        txt.append("no orbit data", style="dim")
        return txt
    if look.el > 0:
        txt.append(f" ▲ {row.sat:<8}", style="bold green")
        txt.append("NOW        ", style="bold green")
        txt.append(f"az {look.az:3.0f}° {compass(look.az):<2}  el {look.el:2.0f}°")
        if p is not None:
            txt.append(f"  max {p.max_el:2.0f}°  LOS in {duration(p.los - view.now)}")
        return txt
    txt.append(f"   {row.sat:<8}", style="bold")
    if p is None:
        txt.append("no pass in the next 24 h", style="dim")
        return txt
    txt.append(f"in {duration(p.aos - view.now):<8}", style="cyan")
    txt.append(f"{p.aos.astimezone():%H:%M}  max ")
    style = "bold green" if p.max_el >= 45 else ("yellow" if p.max_el >= 20 else "dim")
    txt.append(f"{p.max_el:2.0f}°", style=style)
    txt.append(f"  rises {compass(p.aos_az)}")
    return txt


def _status(view: SatView) -> Text:
    txt = Text(" ", no_wrap=True, overflow="ellipsis")
    ch = view.channel
    if ch is None:
        txt.append(":sat <name> [channel] tunes at the next pass", style="dim")
        return txt
    tracking = view.state is TrackState.TRACKING
    txt.append(
        "TRACKING " if tracking else "ARMED ", style="bold green" if tracking else "bold yellow"
    )
    txt.append(f"{ch.sat} {ch.name}  {ch.freq:.3f} {ch.mode}")
    if view.shift_hz is not None:
        txt.append(f"  Doppler {view.shift_hz / 1000:+.1f} kHz", style="cyan")
    if view.note:
        txt.append(f"  {view.note}", style="bold yellow")
    return txt


def render_view(view: SatView) -> Text:
    lines = [_status(view)]
    lines += [_row(r, view) for r in view.rows[:_MAX_ROWS]]
    return Text("\n").join(lines)


class SatPanel(Static):
    """Next passes; takes the place of the Propagation panel while it is shown."""

    def on_mount(self) -> None:
        self.border_title = "Satellites"
        self.update(Text(" Loading orbits…", style="dim"))

    def render_data(self, view: SatView) -> None:
        self.border_subtitle = view.problem
        self.update(render_view(view))
