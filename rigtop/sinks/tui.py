"""Full-screen TUI dashboard using Textual."""

from __future__ import annotations

import datetime
import re
import threading
import time as _time
from collections import deque
from typing import TYPE_CHECKING, ClassVar

from loguru import logger
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.suggester import Suggester
from textual.widget import Widget
from textual.widgets import Button, Header, Input, Label, RichLog, Select, Static
from textual.worker import get_current_worker

from rigtop.config import RigConfig, SatellitesConfig
from rigtop.geo import format_position, maidenhead
from rigtop.graywolf_launcher import port_open
from rigtop.rig_clock import RigClock
from rigtop.sat_service import SatService, SatView
from rigtop.sat_tracker import TrackState
from rigtop.sinks import PositionSink, register_sink
from rigtop.sinks.position_picker import (
    PICKER_KEY,
    PositionLine,
    PositionPicker,
    unavailable_reason,
)
from rigtop.sinks.sat_panel import SatPanel
from rigtop.sources import Position, rig_own_fix
from rigtop.sources.rigctld import optional_read
from rigtop.watchdog import TxWatchdog
from rigtop.zones import lookup as _zone_lookup

if TYPE_CHECKING:
    from collections.abc import Callable

    from rigtop.sources.icom_civ import IcomFilter

# ── APRS / message buffer classes (used by aprsis sink + cli.py) ───────────


class AprsBuffer:
    """Ring buffer of incoming APRS-IS packets for display."""

    _RF_TOKENS: ClassVar[set[str]] = {"qAR", "qAr", "qAo", "qAO"}

    def __init__(self, maxlen: int = 200) -> None:
        self._lines: deque[tuple[str, str]] = deque(maxlen=maxlen)

    @staticmethod
    def _classify(raw: str) -> str:
        if ">" in raw:
            header = raw.split(":", 1)[0]
            path = header.split(">", 1)[1] if ">" in header else ""
            tokens = {t.strip().rstrip("*") for t in path.split(",")}
            if tokens & AprsBuffer._RF_TOKENS:
                return "rf"
        return "is"

    def push(self, line: str, source: str | None = None) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        src = source if source else self._classify(line)
        self._lines.append((src, f"{ts}  {line}"))

    def render(self, max_lines: int = 8, empty_text: str = "(no traffic)") -> Text:
        tail = list(self._lines)[-max_lines:]
        txt = Text()
        if not tail:
            txt.append(f" {empty_text}", style="dim")
            return txt
        for i, (source, line) in enumerate(tail):
            style = "yellow" if source == "rf-local" else ("green" if source == "rf" else "cyan")
            txt.append(f" {line}", style=style)
            if i < len(tail) - 1:
                txt.append("\n")
        return txt


_APRSD_MARK = {"acked": " ✓", "rejected": " ✗ rejected", "expired": " ✗ no ack",
                 "failed": " ✗ failed"}  # fmt: skip


def _clean(text: str) -> str:
    """One display line from service-supplied text: no escape sequences, no control characters
    and no line breaks (they would corrupt the terminal or split the row)."""
    text = _CTRL_RE.sub("", _ANSI_RE.sub("", text))
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def _aprsd_row(m: dict) -> tuple[str, str, str]:
    """(direction "tx"/"rx", peer, display line) for one aprsd message object."""
    try:
        when = datetime.datetime.fromisoformat(str(m.get("created", ""))).astimezone()
        ts = when.strftime("%H:%M:%S")
    except ValueError:
        ts = "--:--:--"
    # Text from the service reaches the terminal: drop escape sequences and control characters.
    peer = _clean(str(m.get("peer", "?")))
    text = _clean(str(m.get("text", "")))
    if m.get("direction") == "out":
        tag = f"{{{m['msgno']}}}" if m.get("msgno") else ""
        return "tx", peer, f"{ts}  >{peer}: {text}{tag}{_APRSD_MARK.get(m.get('state'), '')}"
    return "rx", peer, f"{ts}  {peer}> {text}"


def _age(seconds: float) -> str:
    """Compact age for a status line: 5s, 3m, 2h."""
    s = max(int(seconds), 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


class MessageBuffer:
    """Ring buffer of APRS messages (sent and received)."""

    def __init__(self, maxlen: int = 100) -> None:
        self._msgs: deque[tuple[str, str, str]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()  # pushed from sink threads, rendered on the UI thread
        self.unread: int = 0
        self._status = ""  # shown under the messages, e.g. a poll error
        self._status_last_ok: float | None = None  # monotonic time of the data shown, if stale
        self._seen_ids: set[str] | None = None  # aprsd ids seen; None until first load

    def push_rx(self, sender: str, text: str, msgno: str = "") -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        tag = f"{{{msgno}}}" if msgno else ""
        with self._lock:
            self._msgs.append(("rx", sender, f"{ts}  {sender}> {text}{tag}"))
            self.unread += 1

    def push_tx(self, dest: str, text: str, msgno: str = "", acked: bool = False) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        tag = f"{{{msgno}}}" if msgno else ""
        status = " ✓" if acked else ""
        with self._lock:
            self._msgs.append(("tx", dest, f"{ts}  >{dest}: {text}{tag}{status}"))

    def _mark_tx(self, msgno: str, suffix: str) -> None:
        with self._lock:
            for i in range(len(self._msgs) - 1, -1, -1):
                d, c, line = self._msgs[i]
                if d == "tx" and f"{{{msgno}}}" in line and "✓" not in line and "✗" not in line:
                    self._msgs[i] = (d, c, line + suffix)
                    break

    def mark_ack(self, msgno: str) -> None:
        self._mark_tx(msgno, " ✓")

    def mark_failed(self, msgno: str, reason: str) -> None:
        self._mark_tx(msgno, f" ✗ {reason}")

    def set_status(self, status: str, last_ok: float | None = None) -> None:
        """Show *status* under the messages; *last_ok* (monotonic) marks them stale with an age."""
        with self._lock:
            self._status = status
            self._status_last_ok = last_ok

    def replace_from_aprsd(self, messages: list[dict]) -> None:
        """Replace the contents with aprsd message objects (oldest first)."""
        rows = [(m, *_aprsd_row(m)) for m in messages]
        with self._lock:
            self._status = ""
            self._status_last_ok = None
            ids = {str(m.get("id", "")) for m, *_ in rows}
            if self._seen_ids is not None:
                self.unread += sum(
                    1
                    for m, direction, *_ in rows
                    if direction == "rx" and str(m.get("id", "")) not in self._seen_ids
                )
            self._seen_ids = ids
            self._msgs.clear()
            self._msgs.extend((direction, peer, line) for _m, direction, peer, line in rows)

    def render(self, max_lines: int = 8) -> Text:
        with self._lock:
            tail = list(self._msgs)[-max_lines:]
            status = self._status
            last_ok = self._status_last_ok
        if status and tail and last_ok is not None:
            status = f"{status} (stale: data is {_age(_time.monotonic() - last_ok)} old)"
        txt = Text()
        if not tail:
            txt.append(f" {status or '(no messages)'}", style="red" if status else "dim")
            return txt
        for i, (direction, _call, line) in enumerate(tail):
            style = "bold yellow" if direction == "rx" else "cyan"
            txt.append(f" {line}", style=style)
            if i < len(tail) - 1:
                txt.append("\n")
        if status:
            txt.append(f"\n {status}", style="red")
        self.unread = 0
        return txt


# ── Direwolf output helpers ─────────────────────────────────────────────────

_ANSI_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")
_CHAN_RE = re.compile(r"^\[\d+[LR]?\]")
_IGATE_RE = re.compile(r"^\[ig\]", re.IGNORECASE)

_DW_STYLES: dict[str, tuple[str, str]] = {
    "rigtop": ("dim", "dim"),
    "error": ("dim red", "bold red"),
    "warn": ("dim yellow", "yellow"),
    "igate": ("dim green", "green"),
    "packet": ("dim cyan", "bold white"),
    "status": ("dim", "dim yellow"),
    "info": ("dim", "white"),
}

_STATUS_KEYWORDS = (
    "Ready to accept",
    "Attached to KISS",
    "Now connected",
    "Check server",
    "connected to IGate",
    "Listening",
    "Dire Wolf",
    "dire wolf",
    "direwolf",
)


def _dw_clean(line: str) -> str:
    return _CTRL_RE.sub("", _ANSI_RE.sub("", line)).strip()


def _dw_tag(line: str) -> str:
    if line.startswith("[rigtop]"):
        return "rigtop"
    low = line.lower()
    if "error" in low or "fatal" in low:
        return "error"
    if "warning" in low:
        return "warn"
    if _IGATE_RE.match(line):
        return "igate"
    if _CHAN_RE.match(line):
        return "packet"
    if any(k in line for k in _STATUS_KEYWORDS):
        return "status"
    return "info"


class DirewolfBuffer:
    """Ring buffer kept for API compatibility; Textual app writes to RichLog directly."""

    def __init__(self, maxlen: int = 200) -> None:
        self._lines: deque[tuple[str, str, str]] = deque(maxlen=maxlen)
        self.packet_count: int = 0
        # Optional secondary callback (set by RigtopApp to forward to RichLog)
        self._forward: list[object] = []  # callable[str] | None stored as list

    def push(self, line: str) -> None:
        clean = _dw_clean(line)
        if not clean:
            return
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        tag = _dw_tag(clean)
        if tag == "packet":
            self.packet_count += 1
        self._lines.append((ts, tag, clean))
        for cb in self._forward:
            try:
                cb(ts, tag, clean)
            except Exception:
                pass

    @property
    def has_content(self) -> bool:
        return bool(self._lines)

    def render(self, max_lines: int = 12) -> Text:
        tail = list(self._lines)[-max_lines:]
        txt = Text(overflow="fold")
        if not tail:
            txt.append(" (no output)", style="dim")
            return txt
        for i, (ts, tag, line) in enumerate(tail):
            ts_style, line_style = _DW_STYLES.get(tag, ("dim", "white"))
            txt.append(f" {ts} ", style=ts_style)
            txt.append(line, style=line_style)
            if i < len(tail) - 1:
                txt.append("\n")
        return txt


# ── Meter rendering ─────────────────────────────────────────────────────────

METER_ORDER = ["STRENGTH", "RFPOWER", "ALC", "SWR", "RFPOWER_METER", "COMP_METER"]
METER_LABELS = {
    "STRENGTH": "S-meter",
    "RFPOWER": "TX pwr",
    "ALC": "ALC",
    "SWR": "SWR",
    "RFPOWER_METER": "Pwr out",
    "COMP_METER": "Comp",
}


def _s_meter_text(db: float) -> str:
    if db <= -54:
        return "S0"
    if db >= 0:
        return f"S9+{db:.0f}"
    return f"S{max(0, int((db + 54) / 6))}"


def _meter_bar(name: str, value: float, width: int = 18) -> Text:
    if name == "STRENGTH":
        norm = (value + 54) / 114
    elif name == "SWR":
        norm = min((value - 1.0) / 4.0, 1.0)
    else:
        norm = value
    norm = max(0.0, min(1.0, norm))
    filled = int(norm * width)
    bar = "█" * filled + "░" * (width - filled)

    if name == "SWR":
        colour = "green" if value < 2.0 else ("yellow" if value < 3.0 else "red")
    elif name == "ALC":
        colour = "green" if value < 0.5 else ("yellow" if value < 0.8 else "red")
    elif name == "STRENGTH":
        colour = "green" if value > -24 else ("yellow" if value > -42 else "dim")
    else:
        colour = "cyan"

    if name == "STRENGTH":
        val_str = f"{_s_meter_text(value)} ({value:+.0f}dB)"
    elif name == "SWR":
        val_str = f"{value:.1f}:1"
    elif name == "RFPOWER":
        val_str = f"{value * 100:.0f}%"
    else:
        val_str = f"{value:.2f}"

    label = METER_LABELS.get(name, name)
    line = Text()
    line.append(f" {label:<8} ", style="bold")
    line.append(bar, style=colour)
    line.append(f"  {val_str}")
    if (name == "SWR" and value >= 3.0) or (name == "ALC" and value >= 0.8):
        line.append("  ⚠", style="bold red blink")
    return line


# ── Rig control rendering ────────────────────────────────────────────────────

#: Continuous levels (0.0-1.0) shown as percentage bars in RigControlPanel
_CTRL_PCT: list[tuple[str, str]] = [
    ("AF", "Vol"),
    ("RF", "RF"),
    ("SQL", "SQL"),
    ("MICGAIN", "Mic"),
    ("RFPOWER", "Pwr"),
]
#: All levels polled from the rig (incl. ATT/PREAMP for RigCommandPanel)
_CTRL_ALL: list[str] = [k for k, _ in _CTRL_PCT] + ["ATT", "PREAMP"]

_CTRL_STEP = 0.05  # 5 % per arrow keypress


def _control_bar(label: str, value: float, width: int = 16, selected: bool = False) -> Text:
    norm = max(0.0, min(1.0, value))
    filled = int(norm * width)
    bar = "█" * filled + "░" * (width - filled)
    pct = f"{norm * 100:.0f}%"
    line = Text()
    arrow = "▶ " if selected else "  "
    line.append(f" {arrow}{label:<5}", style="bold cyan" if selected else "bold")
    line.append(bar, style="bold cyan" if selected else "cyan")
    line.append(f"  {pct:>4}", style="bold" if selected else "")
    return line


class RigControlPanel(Static, can_focus=True):
    """Horizontal continuous-level bars — Tab to focus, ◄► select control, ▲▼ adjust."""

    BINDINGS: ClassVar[list] = [
        Binding("left", "prev_ctrl", "Prev", show=False),
        Binding("right", "next_ctrl", "Next", show=False),
        Binding("up", "increase", "+5%", show=False),
        Binding("down", "decrease", "-5%", show=False),
        Binding("escape", "blur_pane", "Done", show=False),
    ]

    def __init__(self, rig, **kwargs) -> None:
        super().__init__(**kwargs)
        self._rig = rig
        self._controls: dict[str, float | None] = {}
        self._available: list[str] = []
        self._sel: int = 0

    def update_rig(self, rig) -> None:
        self._rig = rig

    def render_data(self, controls: dict[str, float | None]) -> None:
        self._controls = controls
        self._available = [k for k, _ in _CTRL_PCT if controls.get(k) is not None]
        if self._sel >= len(self._available):
            self._sel = max(0, len(self._available) - 1)
        self._redraw()

    def _redraw(self) -> None:
        sel_key = self._available[self._sel] if self._available and self.has_focus else None
        txt = Text()
        parts: list[Text] = []
        for key, label in _CTRL_PCT:
            val = self._controls.get(key)
            if val is None:
                continue
            parts.append(_control_bar(label, val, width=8, selected=(sel_key == key)))
        if parts:
            txt.append(" ")
            for i, part in enumerate(parts):
                txt.append_text(part)
                if i < len(parts) - 1:
                    txt.append("   ")
        else:
            txt.append(" No control data", style="dim")
        hint = "  [◄► select · ▲▼ adjust · Esc]" if self.has_focus else ""
        self.border_title = f"Controls{hint}"
        self.update(txt)

    def on_focus(self) -> None:
        self._redraw()

    def on_blur(self) -> None:
        self._redraw()

    def action_prev_ctrl(self) -> None:
        if self._available:
            self._sel = (self._sel - 1) % len(self._available)
            self._redraw()

    def action_next_ctrl(self) -> None:
        if self._available:
            self._sel = (self._sel + 1) % len(self._available)
            self._redraw()

    def action_increase(self) -> None:
        self._adjust(+1)

    def action_decrease(self) -> None:
        self._adjust(-1)

    def action_blur_pane(self) -> None:
        self.blur()

    def _adjust(self, direction: int) -> None:
        if not self._available:
            return
        key = self._available[self._sel]
        current = self._controls.get(key)
        if current is None:
            return
        new_val = round(max(0.0, min(1.0, current + direction * _CTRL_STEP)), 2)
        if self._rig.set_level(key, new_val):
            self._controls[key] = new_val
            self._redraw()


class RigCommandPanel(Widget):
    """Freq step buttons, mode dropdown, ATT/Pre/NB/NR controls."""

    _PRE_STEPS: ClassVar[list[int]] = [0, 1]  # off / on — hamlib uses index (0=off, 1=preamp 1)

    class ControlChanged(Message):
        """Posted when a level or function is changed via a panel button."""

        def __init__(self, key: str, value: float) -> None:
            super().__init__()
            self.key = key
            self.value = value

    def __init__(self, rig, rig_config: RigConfig | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._rig = rig
        # Rig capability hints — derived from RigConfig, with safe defaults
        _cfg = rig_config if rig_config is not None else RigConfig()
        self._modes: list[str] = list(_cfg.modes)
        self._att_steps: list[int] = list(_cfg.att_steps)
        self._att_settable: bool = _cfg.att_settable
        self._has_data: bool = _cfg.has_data_modes
        # Derive data-mode maps only when data modes are enabled for this rig.
        # Keeping them empty when disabled prevents accidental use elsewhere.
        if self._has_data:
            _pkt = {"FM": "PKTFM", "USB": "PKTUSB", "LSB": "PKTLSB"}
            self._data_on_map: dict[str, str] = {k: v for k, v in _pkt.items() if v in self._modes}
            self._data_off_map: dict[str, str] = {v: k for k, v in self._data_on_map.items()}
        else:
            self._data_on_map = {}
            self._data_off_map = {}
        self._freq_hz: int | None = None
        self._att_idx: int = 0
        self._pre_idx: int = 0
        self._nb_on: bool = False
        self._nr_on: bool = False
        self._has_filters = isinstance(getattr(rig, "civ_address", None), int)
        self._data_active: bool = False
        self._updating = False

    def compose(self) -> ComposeResult:
        yield Select([(m, m) for m in self._modes], id="mode-sel")
        yield Button("◄◄", id="step-m10k", classes="step")
        yield Button("◄", id="step-m1k", classes="step")
        yield Label("—", id="freq-lbl")
        yield Button("►", id="step-p1k", classes="step")
        yield Button("►►", id="step-p10k", classes="step")
        yield Button("ATT: off", id="att-btn", classes="cycle")
        yield Button("Pre: off", id="pre-btn", classes="cycle")
        yield Button("NB: off", id="nb-btn", classes="cycle")
        yield Button("NR: off", id="nr-btn", classes="cycle")
        with Vertical(id="data-col"):  # stacked: a row has no room for one more at 120 columns
            if self._has_data:
                yield Button("Data: off", id="data-btn", classes="cycle")
            if self._has_filters:
                yield Button("FIL —", id="fil-btn", classes="cycle")

    def show_filter(self, number: int | None, width: int | None) -> None:
        if self._has_filters and self.is_mounted:
            hz = f" {width}" if width else ""
            self.query_one("#fil-btn", Button).label = f"FIL{number}{hz}" if number else "FIL —"

    def render_data(
        self,
        freq: str | None,
        mode: str | None,
        controls: dict[str, float | None],
    ) -> None:
        if freq:
            try:
                self._freq_hz = int(float(freq))
                mhz = f"{self._freq_hz / 1e6:.6f} MHz"
            except ValueError, TypeError:
                self._freq_hz = None
                mhz = "—"
        else:
            self._freq_hz = None
            mhz = "—"
        try:
            self.query_one("#freq-lbl", Label).update(mhz)
        except Exception:
            return  # not yet mounted

        self._updating = True
        try:
            if mode and mode in self._modes:
                self.query_one("#mode-sel", Select).value = mode
        except Exception:
            pass
        finally:
            self._updating = False

        if mode and self._has_data:
            self._data_active = mode in self._data_off_map
            try:
                self.query_one("#data-btn", Button).label = self._data_label()
            except Exception:
                pass

        att_raw = controls.get("ATT")
        if att_raw is not None:
            self._att_idx = min(
                range(len(self._att_steps)),
                key=lambda i: abs(self._att_steps[i] - att_raw),
            )
            try:
                self.query_one("#att-btn", Button).label = self._att_label()
            except Exception:
                pass

        pre_raw = controls.get("PREAMP")
        if pre_raw is not None:
            # Treat any non-zero value as "on" — rigs may return a dB value (10)
            # or an index (1), but both are > 0 when the preamp is active.
            self._pre_idx = 0 if not pre_raw else 1
            try:
                self.query_one("#pre-btn", Button).label = self._pre_label()
            except Exception:
                pass

        nb_raw = controls.get("NB")
        if nb_raw is not None:
            self._nb_on = bool(nb_raw)
            try:
                self.query_one("#nb-btn", Button).label = self._nb_label()
            except Exception:
                pass

        nr_raw = controls.get("NR")
        if nr_raw is not None:
            self._nr_on = bool(nr_raw)
            try:
                self.query_one("#nr-btn", Button).label = self._nr_label()
            except Exception:
                pass

    def _att_label(self) -> str:
        v = self._att_steps[self._att_idx]
        return f"ATT: {v} dB" if v else "ATT: off"

    def _pre_label(self) -> str:
        return "Pre: on" if self._pre_idx else "Pre: off"

    def _nb_label(self) -> str:
        return "NB: on" if self._nb_on else "NB: off"

    def _nr_label(self) -> str:
        return "NR: on" if self._nr_on else "NR: off"

    def _data_label(self) -> str:
        return "Data: on" if self._data_active else "Data: off"

    @on(Button.Pressed)
    def _handle_button(self, event: Button.Pressed) -> None:
        try:
            self._dispatch_button(event)
        except OSError as e:  # ConnectionError / TimeoutError from rigctld
            self.notify(f"rigctld: {e}", title="Rig error", severity="error")

    def _dispatch_button(self, event: Button.Pressed) -> None:
        btn_id = str(event.button.id)
        step_map = {
            "step-m10k": -10_000,
            "step-m1k": -1_000,
            "step-p1k": +1_000,
            "step-p10k": +10_000,
        }
        if btn_id in step_map and self._freq_hz is not None:
            self._rig.set_freq(self._freq_hz + step_map[btn_id])
        elif btn_id == "att-btn":
            if not self._att_settable:
                self.notify("ATT: not settable via hamlib for this rig", severity="warning")
                return
            self._att_idx = (self._att_idx + 1) % len(self._att_steps)
            val = float(self._att_steps[self._att_idx])
            if self._rig.set_level("ATT", val):
                # Read back to confirm and get the actual ATT value
                actual = self._rig.get_level("ATT")
                if actual is not None:
                    self._att_idx = min(
                        range(len(self._att_steps)),
                        key=lambda i: abs(self._att_steps[i] - actual),
                    )
                    val = actual
                self.query_one("#att-btn", Button).label = self._att_label()
                self.post_message(self.ControlChanged("ATT", val))
            else:
                self._att_idx = (self._att_idx - 1) % len(self._att_steps)  # revert
                self.notify("ATT: set failed", severity="error")
        elif btn_id == "pre-btn":
            self._pre_idx = (self._pre_idx + 1) % len(self._PRE_STEPS)
            val = float(self._PRE_STEPS[self._pre_idx])
            if self._rig.set_level("PREAMP", val):
                # Read back to verify the rig actually accepted the change
                actual = self._rig.get_level("PREAMP")
                if actual is not None:
                    self._pre_idx = 0 if not actual else 1
                    val = actual
                self.query_one("#pre-btn", Button).label = self._pre_label()
                self.post_message(self.ControlChanged("PREAMP", val))
            else:
                self._pre_idx = (self._pre_idx - 1) % len(self._PRE_STEPS)  # revert
        elif btn_id == "nb-btn":
            self._nb_on = not self._nb_on
            if self._rig.set_func("NB", self._nb_on):
                self.query_one("#nb-btn", Button).label = self._nb_label()
                self.post_message(self.ControlChanged("NB", float(self._nb_on)))
            else:
                self._nb_on = not self._nb_on  # revert on failure
        elif btn_id == "nr-btn":
            self._nr_on = not self._nr_on
            if self._rig.set_func("NR", self._nr_on):
                self.query_one("#nr-btn", Button).label = self._nr_label()
                self.post_message(self.ControlChanged("NR", float(self._nr_on)))
            else:
                self._nr_on = not self._nr_on  # revert on failure
        elif btn_id == "data-btn":
            cur = self._rig.get_mode() or ""
            if self._data_active:
                target = self._data_off_map.get(cur)
            else:
                target = self._data_on_map.get(cur)
            if target and self._rig.set_mode(target):
                self._data_active = not self._data_active
                self.query_one("#data-btn", Button).label = self._data_label()

    @on(Select.Changed, "#mode-sel")
    def _mode_changed(self, event: Select.Changed) -> None:
        if not self._updating and event.value is not Select.BLANK:
            self._rig.set_mode(str(event.value))


# ── Waterfall panel ─────────────────────────────────────────────────────────


class WaterfallPanel(Static):
    """Equalizer-style waterfall — vertical bars per poll, newest column on the left."""

    # 9-step vertical block characters (0 = empty … 8 = full)
    _VBLOCKS: ClassVar[str] = " ▁▂▃▄▅▆▇█"

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._history: deque[float | None] = deque(maxlen=300)
        self.border_title = "Signal"

    def on_mount(self) -> None:
        self._redraw()

    def on_resize(self) -> None:
        self._redraw()

    def push(self, strength: float | None) -> None:
        self._history.appendleft(strength)
        self._redraw()

    def _redraw(self) -> None:
        w, h = self.size
        if w == 0 or h == 0:
            self.update("")
            return
        width = max(1, w - 2)  # 1-char border each side
        height = max(1, h - 2)  # 1-char border top and bottom

        cols = list(self._history)[:width]
        while len(cols) < width:
            cols.append(None)

        txt = Text(overflow="fold")
        for r in range(height):
            rbf = height - 1 - r  # rows-from-bottom for this display row
            frac = rbf / max(height - 1, 1)
            for val in cols:
                if val is None:
                    txt.append(" ")
                    continue
                norm = max(0.0, min(1.0, (val + 54) / 114))
                total_sub = int(norm * height * 8)
                sub_in_row = max(0, min(8, total_sub - rbf * 8))
                char = self._VBLOCKS[sub_in_row]
                # Classic equalizer gradient: green base → yellow mid → red peak
                if sub_in_row == 0:
                    style = ""
                elif frac < 0.6:
                    style = "green"
                elif frac < 0.85:
                    style = "yellow"
                else:
                    style = "bold red"
                txt.append(char, style=style)
            if r < height - 1:
                txt.append("\n")
        self.update(txt)


# ── Command completion ──────────────────────────────────────────────────────


# Commands that would move the rig or start a transmitting modem during a satellite pass.
_CIV_HINT = "Check that the CI-V address is the default"
_BLOCKED_BY_SATELLITE = frozenset({"aprs", "packet", "dw", "modem", "freq"})


#: What :help shows for each command. A test keeps it, the completions and the commands in step.
COMMAND_HELP: dict[str, str] = {
    "freq": "freq <MHz>",
    "mode": "mode <MODE> [<width Hz>]",
    "fil": "fil [1|2|3]",
    "width": "width [<Hz>]",
    "data": "data [on|off]",
    "vol": "vol <0-100>",
    "rf": "rf <0-100>",
    "sql": "sql <0-100>",
    "mic": "mic <0-100>",
    "pwr": "pwr <0-100>",
    "att": "att [off|<dB>]",
    "pre": "pre [off|on]",
    "clock": "clock [set]",
    "sat": "sat [<name> [channel]|off]",
    "aprs": "aprs [on|off]",
    "aprsis": "aprsis [on|off]",
    "packet": "packet [on|off]",
    "beacon": "beacon [on|off]",
    "dw": "dw [aprs]",
    "msg": "msg <CALL> <text>",
    "gps": "gps (or F2: GPS source via aprsd)",
    "nmea": "nmea [on|off] (NMEA sentences)",
    "gpsd": "gpsd [on|off] (gpsd server)",
    "civ": "civ [on|off]",
    "wsjtx": "wsjtx [on|off]",
    "scan": "scan",
    "info": "info",
    "help": "help",
    "q": "q",
}
#: Second names, left out of :help.
COMMAND_ALIASES = {"send": "msg", "quit": "q", "modem": "dw"}


def _modem_name(*parts) -> str:
    """ "Direwolf" or "Graywolf", from the launcher or the KISS client."""
    labels = (getattr(part, "label", None) for part in parts)
    return next((label for label in labels if isinstance(label, str)), "Direwolf")


class CommandSuggester(Suggester):
    """Inline ghost-text completion for rigtop commands."""

    _COMMANDS: ClassVar[dict[str, list[str]]] = {
        "aprs": ["on", "off"],
        "aprsis": ["on", "off"],
        "packet": ["on", "off"],
        "wsjtx": ["on", "off"],
        "nmea": ["on", "off"],
        "gpsd": ["on", "off"],
        "civ": ["on", "off"],
        "data": ["on", "off"],
        "dw": ["aprs"],
        "modem": ["aprs"],
        "freq": ["<MHz>"],
        "fil": ["1", "2", "3"],
        "width": ["<Hz>"],
        "help": [],
        "beacon": ["on", "off"],
        "vol": ["<0-100>"],
        "rf": ["<0-100>"],
        "sql": ["<0-100>"],
        "mic": ["<0-100>"],
        "pwr": ["<0-100>"],
        "att": ["off", "6", "12", "18"],
        "pre": ["off", "on", "10", "20"],
        "info": [],
        "mode": ["USB", "LSB", "FM", "AM", "CW", "CWR", "PKTUSB", "PKTLSB", "PKTFM"],
        "msg": ["<CALL> <text>"],
        "send": ["<CALL> <text>"],
        "q": [],
        "quit": [],
        "scan": [],
        "gps": [],
        "clock": ["set"],
        "sat": ["iss", "off", "so-50", "ao-91", "po-101", "rs-44"],
    }

    def __init__(self) -> None:
        super().__init__(use_cache=False, case_sensitive=False)

    async def get_suggestion(self, value: str) -> str | None:
        # A leading ":" is optional in a command (see RigtopApp.execute_command): complete the
        # rest and put the colon back so the ghost text still extends what was typed.
        if value.startswith(":"):
            found = self._complete(value[1:])
            return f":{found}" if found else None
        return self._complete(value)

    def _complete(self, value: str) -> str | None:
        if not value:
            return None
        parts = value.split()
        if not parts:
            return None
        # Completing command name
        if len(parts) == 1 and not value.endswith(" "):
            prefix = parts[0].lower()
            for cmd in sorted(self._COMMANDS):
                if cmd.startswith(prefix) and cmd != prefix:
                    return cmd
            return None
        # Completing argument
        cmd = parts[0].lower()
        candidates = self._COMMANDS.get(cmd, [])
        if not candidates:
            return None
        arg_prefix = parts[1] if len(parts) > 1 and not value.endswith(" ") else ""
        for arg in candidates:
            if arg.lower().startswith(arg_prefix.lower()):
                full = f"{parts[0]} {arg}"
                return full if full.lower() != value.lower().rstrip() else None
        return None


# ── Textual widgets ─────────────────────────────────────────────────────────


class AprsPanel(Static):
    """Bottom-left pane: live RF/APRS traffic from buffer."""

    def render_data(self, buf: AprsBuffer | None, title: str = "RF Traffic") -> None:
        self.border_title = title
        is_aprs = "APRS" in title
        empty = "(no APRS traffic)" if is_aprs else "(no packets received)"
        if buf is None:
            txt = Text()
            txt.append(f" {empty}", style="dim")
            self.update(txt)
        else:
            self.update(buf.render(max_lines=8, empty_text=empty))


class MsgPanel(Static):
    """Bottom-right pane: packet message log (sent + received)."""

    def render_data(self, buf: MessageBuffer | None, title: str = "Messages") -> None:
        unread = f"  {buf.unread} unread" if buf and buf.unread else ""
        self.border_title = f"{title}{unread}"
        if buf is None:
            txt = Text()
            txt.append(" (no messages)", style="dim")
            self.update(txt)
        else:
            self.update(buf.render(max_lines=8))


class RigPanel(Static):
    """Left/right top pane: frequency, mode, PTT state and meter bars."""

    def render_data(
        self,
        freq: str | None,
        mode: str | None,
        passband: int | None,
        ptt: bool | None,
        meters: dict[str, float],
        rig_name: str,
        wd_tripped: bool,
        has_cat: bool = True,
    ) -> None:
        txt = Text()
        if rig_name:
            txt.append(f" {rig_name}\n", style="bold cyan")
        if not has_cat:
            txt.append(" No CAT control\n", style="dim")
            txt.append(" (frequency, mode and meters are not available)\n", style="dim")
            self.update(txt)
            return
        # Frequency
        if freq:
            try:
                mhz = f"{float(freq) / 1e6:.6f} MHz"
            except ValueError, TypeError:
                mhz = str(freq)
        else:
            mhz = "—"
        freq_style = "bold red" if ptt else "bold green"
        txt.append(f" {mhz}\n", style=freq_style)
        # Mode
        if mode:
            pb = f"  ({passband} Hz)" if passband else ""
            txt.append(f" {mode}{pb}\n", style="bold")
        # PTT / watchdog
        if ptt:
            txt.append(" ● TX\n", style="bold red blink")
        elif wd_tripped:
            txt.append(" ⚠ WATCHDOG\n", style="bold yellow blink")
        elif ptt is None:
            txt.append(" ? PTT unknown\n", style="bold yellow")
        else:
            txt.append(" ○ RX\n", style="dim green")
        txt.append("\n")
        # Meter bars
        shown = False
        for name in METER_ORDER:
            if name in meters:
                txt.append_text(_meter_bar(name, meters[name]))
                txt.append("\n")
                shown = True
        if not shown:
            txt.append(" No meter data\n", style="dim")
        self.update(txt)


class StationPanel(Static):
    """Right top pane: GPS position, grid, zones, country, altitude, uptime."""

    def render_data(
        self,
        pos: Position | None,
        grid: str,
        gps_src: str,
        start_time: float,
        location: dict | None = None,
        beacon_enabled: bool | None = None,
    ) -> None:
        COL = 8  # label column width (including trailing space)
        M = " "  # left margin

        txt = Text()

        def lbl(text: str) -> None:
            txt.append(f"{M}{text:<{COL - 1}} ", style="dim")

        if pos is None:
            txt.append(f"{M}No GPS fix\n", style="yellow")
        else:
            lbl("Pos")
            txt.append(f"{format_position(pos.lat, pos.lon)}\n", style="bold white")

            lbl("Grid")
            txt.append(f"{grid}\n", style="bold green")

            if location:
                cq = location.get("cq", "?")
                iaru = location.get("iaru", "?")
                cc = location.get("cc", "")
                country = location.get("country", "")
                lbl("Zones")
                txt.append(f"CQ {cq}  ITU {iaru}\n", style="cyan")
                if country:
                    lbl("Country")
                    if cc:
                        txt.append(f"{cc}  ", style="bold cyan")
                    txt.append(f"{country}\n", style="cyan")

            if pos.alt is not None:
                lbl("Alt")
                txt.append(f"{pos.alt:.0f} m\n", style="bold")

        lbl("GPS")
        gps_style = "bold" if gps_src == "rig" else ("yellow" if gps_src else "dim")
        txt.append(f"{gps_src or '—'}\n", style=gps_style)

        if beacon_enabled is not None:
            lbl("Beacon")
            if beacon_enabled:
                txt.append("● ON\n", style="bold green")
            else:
                txt.append("○ OFF\n", style="dim red")

        uptime_s = int(_time.monotonic() - start_time)
        h, rem = divmod(uptime_s, 3600)
        m, s = divmod(rem, 60)
        lbl("Up")
        txt.append(f"{h:02d}:{m:02d}:{s:02d}", style="dim")  # no trailing newline: no blank row
        self.update(txt)


# ── Propagation data ─────────────────────────────────────────────────────────

_BAND_ORDER: list[str] = ["80m-40m", "30m-20m", "17m-15m", "12m-10m"]
_VHF_BAND_ORDER: list[tuple[str, str]] = [
    ("50mhz", "50 MHz "),
    ("144mhz", "144MHz "),
    ("222mhz", "222MHz "),
    ("432mhz", "432MHz "),
]
_COND_STYLE: dict[str, str] = {"Good": "bold green", "Fair": "bold yellow", "Poor": "bold red"}
_AURORA_STYLE: dict[str, str] = {
    "No Aurora": "bold green",
    "No": "bold green",
    "Minor": "bold yellow",
    "Active": "bold red",
    "Major": "bold red",
}


def _parse_bands(elements) -> dict[str, dict[str, str]]:
    bands: dict[str, dict[str, str]] = {}
    for el in elements:
        name = el.get("name", "")
        time = el.get("time", "")
        cond = (el.text or "").strip()
        if name and time and cond:
            if name not in bands:
                bands[name] = {}
            bands[name][time] = cond
    return bands


def _append_band_row(txt: Text, label: str, cond: dict, margin: str = " ") -> None:
    day = cond.get("day", "?")
    night = cond.get("night", "?")
    txt.append(f"{margin}{label}", style="dim")
    txt.append("☀ ", style="yellow")
    txt.append(f"{day:<5}", style=_COND_STYLE.get(day, "dim"))
    txt.append(" ☾ ", style="cyan")
    txt.append(night, style=_COND_STYLE.get(night, "dim"))
    txt.append("\n")


def _fetch_propagation() -> dict | None:
    """Fetch solar propagation data from HamQSL XML feed.

    Returns a dict with keys: sfi, sn, aindex, kindex, xray, updated, bands.
    bands is a nested dict: {band_name: {day: condition, night: condition}}.
    Returns None on any network or parse failure.
    """
    import urllib.request
    import xml.etree.ElementTree as ET

    url = "https://www.hamqsl.com/solarxml.php"
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            xml_data = resp.read()
        root = ET.fromstring(xml_data)
        solar = root.find(".//solardata")
        if solar is None:
            return None
        result: dict = {}
        for tag, key in (
            ("solarflux", "sfi"),
            ("aindex", "aindex"),
            ("kindex", "kindex"),
            ("xray", "xray"),
            ("sunspots", "sn"),
            ("updated", "updated"),
        ):
            el = solar.find(tag)
            if el is not None and el.text:
                result[key] = el.text.strip()
        result["bands"] = _parse_bands(solar.findall(".//calculatedconditions/band"))
        vhf: dict = {"aurora": {}, "bands": {}}
        vhf_section = solar.find("calculatedvhf")
        if vhf_section is not None:
            for ph in vhf_section.findall("phenomenon"):
                ph_name = ph.get("name", "")
                ph_loc = ph.get("location", "")
                ph_val = (ph.text or "").strip()
                if ph_name == "vhf-aurora":
                    vhf["aurora"]["vhf"] = ph_val
                elif ph_name == "aurora" and ph_loc:
                    vhf["aurora"][ph_loc] = ph_val
            vhf["bands"] = _parse_bands(vhf_section.findall("band"))
        result["vhf"] = vhf
    except Exception as exc:
        logger.debug("Propagation fetch failed: {}", exc)
        return None
    else:
        return result


class PropagationPanel(Static):
    """Shows solar propagation indices and HF band conditions (HamQSL feed)."""

    def on_mount(self) -> None:
        self.border_title = "Propagation"
        txt = Text()
        txt.append(" Fetching…", style="dim")
        self.update(txt)

    def render_data(self, data: dict | None) -> None:
        self.border_title = "Propagation"
        M = " "

        if data is None:
            txt = Text()
            txt.append(f"{M}No propagation data — check network", style="dim red")
            self.update(txt)
            return

        # ── Solar indices row ────────────────────────────────────────────────
        sfi = data.get("sfi", "?")
        sn = data.get("sn", "?")
        aindex = data.get("aindex", "?")
        kindex = data.get("kindex", "?")
        xray = data.get("xray", "")

        def _int_or_none(val: str) -> int | None:
            try:
                return int(val)
            except ValueError, TypeError:
                return None

        aval = _int_or_none(str(aindex))
        astyle = (
            "bold green"
            if aval is not None and aval <= 7
            else ("bold yellow" if aval is not None and aval <= 29 else "bold red")
        )
        kval = _int_or_none(str(kindex))
        kstyle = (
            "bold green"
            if kval is not None and kval <= 2
            else ("bold yellow" if kval is not None and kval <= 4 else "bold red")
        )

        left = Text()
        left.append(f"{M}SFI ", style="dim")
        left.append(f"{sfi}", style="bold cyan")
        left.append("  SN ", style="dim")
        left.append(f"{sn}", style="bold cyan")
        left.append("  A ", style="dim")
        left.append(f"{aindex}", style=astyle)
        left.append("  K ", style="dim")
        left.append(f"{kindex}", style=kstyle)
        if xray:
            left.append("  X-ray ", style="dim")
            xstyle = (
                "bold red"
                if xray.startswith(("X", "M"))
                else ("bold yellow" if xray.startswith("C") else "dim")
            )
            left.append(xray, style=xstyle)
        left.append("\n")

        # ── HF band conditions ───────────────────────────────────────────────
        bands: dict[str, dict[str, str]] = data.get("bands", {})
        for band_name in _BAND_ORDER:
            cond = bands.get(band_name, {})
            if cond:
                _append_band_row(left, f"{band_name:<9}", cond)

        # ── Timestamp ────────────────────────────────────────────────────────
        updated = data.get("updated", "")
        if updated:
            left.append(f"{M}{updated}", style="dim")

        # ── VHF/UHF + Aurora column ──────────────────────────────────────────
        right = Text()
        vhf = data.get("vhf", {})
        aurora = vhf.get("aurora", {})
        aurora_n = aurora.get("north", "")
        aurora_s = aurora.get("south", "")
        aurora_vhf = aurora.get("vhf", "")

        right.append(f"{M}Aurora ", style="dim")
        if aurora_n:
            right.append("N ", style="dim")
            right.append(aurora_n, style=_AURORA_STYLE.get(aurora_n, "dim"))
        if aurora_s:
            right.append("  S ", style="dim")
            right.append(aurora_s, style=_AURORA_STYLE.get(aurora_s, "dim"))
        if aurora_vhf:
            right.append("  VHF ", style="dim")
            right.append(aurora_vhf, style=_AURORA_STYLE.get(aurora_vhf, "dim"))
        if not (aurora_n or aurora_s or aurora_vhf):
            right.append("—", style="dim")
        right.append("\n")

        vhf_bands: dict[str, dict[str, str]] = vhf.get("bands", {})
        for band_key, band_label in _VHF_BAND_ORDER:
            cond = vhf_bands.get(band_key, {})
            if cond:
                _append_band_row(right, band_label, cond)

        table = Table.grid(padding=(0, 2))
        table.add_column()
        table.add_column()
        table.add_row(left, right)
        self.update(table)


class ConnectionBar(Static):
    """Multi-line connection status for all active sinks and sources."""

    _ACTIVE: ClassVar[set[str]] = {"receiving", "open", "listening", "ready"}

    def render_data(self, sinks: list, dw_launcher=None, dw_client=None, rig=None) -> None:
        self.border_title = "Connections"
        lines: list[Text] = []

        if rig is not None and hasattr(rig, "connections"):
            lines.extend(self._fmt_conn(c) for c in rig.connections())

        for sink in sinks:
            if type(sink).__name__ == "TuiSink":
                continue
            if hasattr(sink, "labelled_connections"):
                lines.extend(self._fmt_conn(c) for c in sink.labelled_connections())
            elif hasattr(sink, "connections"):
                lines.extend(self._fmt_conn(c) for c in sink.connections())
            elif hasattr(sink, "connected"):
                connected = sink.connected
                name = type(sink).__name__.replace("Sink", "").replace("Source", "")
                icon = "●" if connected else "○"
                colour = "green" if connected else "dim red"
                row = Text()
                row.append(f" {icon} ", style=colour)
                row.append(name, style="bold" if connected else "dim")
                lines.append(row)

        if dw_client is not None and hasattr(dw_client, "connections"):
            lines.extend(self._fmt_conn(c) for c in dw_client.connections())

        if dw_launcher is not None:
            running = dw_launcher.running
            active = dw_launcher.active_config or ""
            profile = active.replace("direwolf-", "").replace(".conf", "")
            icon = "●" if running else "○"
            colour = "green" if running else "dim"
            row = Text()
            row.append(f" {icon} ", style=colour)
            row.append(_modem_name(dw_launcher), style="bold" if running else "dim")
            if profile:
                row.append(f"  {profile}", style=colour)
            row.append("  running" if running else "  stopped", style=colour)
            lines.append(row)

        if not lines:
            txt = Text()
            txt.append(" No monitored connections", style="dim")
            self.update(txt)
            return

        txt = Text()
        for i, line in enumerate(lines):
            txt.append_text(line)
            if i < len(lines) - 1:
                txt.append("\n")
        self.update(txt)

    # Column widths: icon(1) name(14) kind(6) status(11) extra
    _COL_NAME = 14
    _COL_KIND = 8
    _COL_STATUS = 11

    def _fmt_conn(self, conn: dict) -> Text:
        status = conn.get("status", "")
        label = conn.get("label", "")
        kind = conn.get("kind", "")
        clients = conn.get("clients", [])
        address = conn.get("address", "")

        active = status in self._ACTIVE
        icon = "●" if active else "○"
        colour = "green" if active else ("dim red" if status == "closed" else "dim")

        row = Text()
        row.append(f" {icon} ", style=colour)
        # Name column — pad to fixed width
        name_col = label[: self._COL_NAME]
        row.append(f"{name_col:<{self._COL_NAME}}", style="bold" if active else "dim")
        # Kind column
        kind_col = (f"[{kind}]" if kind else "")[: self._COL_KIND]
        row.append(f"   {kind_col:<{self._COL_KIND}}", style="dim")
        # Status column
        status_col = status[: self._COL_STATUS]
        row.append(f"   {status_col:<{self._COL_STATUS}}", style=colour)
        # Extra: address / packet count / connected clients
        if address:
            row.append(f"   {address}", style="dim")
        if isinstance(clients, int) and clients > 0:
            row.append(f"  {clients} pkts", style="dim cyan")
        elif isinstance(clients, list) and clients:
            row.append(f"  ← {', '.join(str(c) for c in clients)}", style="dim cyan")
        return row


# ── Main Textual application ────────────────────────────────────────────────


class RigtopApp(App[None]):
    """Textual rigtop dashboard."""

    CSS = """
    Screen {
        layout: vertical;
        overflow: hidden hidden;
    }
    #top-row {
        height: 12;
    }
    RigPanel {
        width: 1fr;
        border: round $accent;
        padding: 0 1;
        height: 100%;
        overflow-y: auto;
    }
    #station-col {
        width: 1fr;
        height: 100%;
    }
    StationPanel {
        width: 100%;
        border: round $primary;
        padding: 0 1;
        height: 1fr;
        overflow-y: auto;
    }
    PositionLine {
        width: 100%;
        height: 1;  /* PositionLine.__init__ makes it 2 when the rig-fix poster adds a line */
        overflow: hidden;
    }
    RigControlPanel {
        height: 3;
        border: round $surface;
        padding: 0 1;
    }
    RigControlPanel:focus {
        border: round $accent;
    }
    RigCommandPanel {
        height: 5;
        border: round $surface;
        layout: horizontal;
        align: center middle;
        padding: 0 1;
    }
    RigCommandPanel Button {
        height: 1;
        min-width: 6;
        border: none;
        margin: 0 1;
    }
    RigCommandPanel #freq-lbl {
        width: 1fr;
        content-align: center middle;
        text-style: bold;
    }
    RigCommandPanel #data-col {
        width: auto;
        height: 3;
        align: left middle;
    }
    RigCommandPanel Select {
        width: 16;
        margin: 0 1;
    }
    PropagationPanel {
        height: 8;  /* 1 indices + 4 bands + 1 timestamp + 2 border; right col adds aurora row */
        border: round $surface;
        padding: 0 1;
        border-title-color: $text-muted;
    }
    SatPanel {
        height: 8;  /* status + 5 satellites + 2 border: swaps with PropagationPanel */
        border: round $surface;
        padding: 0 1;
        border-title-color: $text-muted;
        border-subtitle-color: $warning;
        display: none;
    }
    WaterfallPanel {
        height: 1fr;
        border: round $surface;
        padding: 0;
    }
    #aprs-row {
        height: 9;
        display: none;
    }
    AprsPanel {
        width: 2fr;
        border: round yellow;
        padding: 0 1;
        height: 100%;
        overflow-y: auto;
    }
    MsgPanel {
        width: 1fr;
        border: round cyan;
        padding: 0 1;
        height: 100%;
        overflow-y: auto;
    }
    ConnectionBar {
        height: 8;
        padding: 0 1;
        border: round $surface;
        border-title-color: $text-muted;
    }
    #dw-log {
        height: 1fr;
        min-height: 3;
        border: round green;
    }
    #cmd-bar {
        dock: bottom;
        height: 3;
        border: tall $accent;
        background: $panel;
    }
    #cmd-prompt {
        width: auto;
        padding: 0 1;
        color: $accent;
        content-align: left middle;
    }
    #cmd-input {
        width: 1fr;
        border: none;
        background: $panel;
    }
    """

    BINDINGS: ClassVar[list] = [
        Binding("ctrl+c", "quit", "Quit", show=False),
        Binding("escape", "clear_input", "Clear", show=False),
        Binding("f1", "show_help", "Help"),
        Binding("colon", "focus_command", "Command"),
        Binding(PICKER_KEY, "gps_picker", "GPS source"),
    ]

    # ── Reactive title badges ──
    _dw_running: reactive[bool] = reactive(False)
    _aprs_is: reactive[bool] = reactive(False)
    _aprs_active: reactive[bool] = reactive(False)
    _packet_active: reactive[bool] = reactive(False)
    _wd_tripped: reactive[bool] = reactive(False)

    def __init__(
        self,
        *,
        rig,
        sinks: list,
        dw_launcher=None,
        dw_client=None,
        dw_buffer: DirewolfBuffer | None = None,
        rigctld_buffer: DirewolfBuffer | None = None,
        aprs_buffer: AprsBuffer | None = None,
        msg_buffer: MessageBuffer | None = None,
        aprs_config=None,
        packet_config=None,
        rig_name: str = "",
        rig_config: RigConfig | None = None,
        interval: float = 0.5,
        meters: bool = True,
        gps_fallback=None,
        static_pos: Position | None = None,
        watchdog=None,
        beacon_disabled: bool = False,
        aprsd_send=None,
        aprsd_position=None,
        rig_fix_poster=None,
        satellites: SatellitesConfig | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._aprsd_send = aprsd_send  # (dest, text) -> SendResult, or None
        self._aprsd_position = aprsd_position  # AprsdPosition (own-position source), or None
        self._rig_fix = rig_fix_poster  # RigFixPoster (rig fix -> aprsd), or None
        self._rig = rig
        self._sinks = sinks
        self._dw_launcher = dw_launcher
        self._dw_client = dw_client
        self._dw_buffer = dw_buffer
        self._rigctld_buffer = rigctld_buffer
        self._aprs_buffer = aprs_buffer
        self._msg_buffer = msg_buffer
        self._aprs_config = aprs_config
        self._packet_config = packet_config
        self._rig_name = rig_name
        self._rig_config = rig_config
        self._interval = interval
        self._meters_enabled = meters
        self._gps_fallback = gps_fallback
        self._static_pos = static_pos
        self._watchdog = watchdog
        self._beacon_disabled = beacon_disabled

        self._modem_name = _modem_name(dw_launcher, dw_client)
        self._sat_config = satellites or SatellitesConfig()
        self._sat = SatService(
            self._sat_config,
            rig,
            launcher=dw_launcher,
            beacon_enabled=lambda: not self._beacon_disabled,
            foreign_modem=self._foreign_graywolf,
            on_view=lambda view: self.call_from_thread(self._show_satellites, view),
            on_event=lambda severity, text: self.call_from_thread(
                self.notify, text, title="Satellites", severity=severity, markup=False
            ),
            alive=lambda: self.is_running,
        )

        self._clock = RigClock(
            rig,
            lambda severity, text: self.call_from_thread(
                self.notify, text, title="Radio clock", severity=severity, timeout=10, markup=False
            ),
            alive=lambda: self.is_running,
        )

        # Poll state
        self._start_time = _time.monotonic()
        # Watchdog runs on the poll thread from raw PTT reads; the display hold below
        # is cosmetic and never feeds it.
        self._wd = TxWatchdog(watchdog)
        self._wd_release_failed: bool = False
        self._wd_rekeying: bool = False
        self._tx_hold_until: float = 0.0
        self._tx_hold_meters: dict[str, float] = {}
        self._gps_reconnect_after: float = 0.0  # monotonic timestamp for next reconnect attempt
        self._saved_freq: int | None = None
        self._saved_mode: str | None = None
        self._last_info: dict = {}
        self._dw_active_config: str = ""  # track last-seen config name
        self._last_controls: dict[str, float | None] = {}
        self._ctrl_poll_n: int = 0
        self._has_filters = isinstance(getattr(rig, "civ_address", None), int)
        self._fil: int | None = None  # FIL1-3 last read from the radio
        self._fil_seen: tuple = ()  # mode and width at that time: a change means read it again
        self._fil_misses: int = 0
        self._fil_retry_at: float = 0.0

    # ── Layout ──────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="top-row"):
            yield RigPanel(id="rig-panel")
            with Vertical(id="station-col"):
                yield StationPanel(id="station-panel")
                if self._aprsd_position is not None:
                    yield PositionLine(self._aprsd_position, self._rig_fix, id="gps-source")
        yield PropagationPanel(id="prop-panel")
        yield SatPanel(id="sat-panel")
        yield WaterfallPanel(id="waterfall")
        if self._rig is not None:
            yield RigControlPanel(self._rig, id="ctrl-panel")
            yield RigCommandPanel(self._rig, rig_config=self._rig_config, id="cmd-panel")
        yield ConnectionBar(id="conn-bar")
        with Horizontal(id="aprs-row"):
            yield AprsPanel(id="aprs-panel")
            yield MsgPanel(id="msg-panel")
        yield RichLog(id="dw-log", highlight=False, markup=False, auto_scroll=True)
        with Horizontal(id="cmd-bar"):
            yield Label("❯ ", id="cmd-prompt")
            yield Input(
                placeholder=(
                    "freq | mode | fil | width | data  •  aprs | packet | sat | msg  •  help | q"
                ),
                id="cmd-input",
                suggester=CommandSuggester(),
            )

    def on_mount(self) -> None:
        self._update_title()
        self._wire_dw_log()
        self._wire_rigctld_log()
        # Replay any buffered Direwolf lines collected before mount
        if self._dw_buffer:
            dw_log = self.query_one("#dw-log", RichLog)
            for ts, tag, line in list(self._dw_buffer._lines):
                self._write_dw_line(dw_log, ts, tag, line)
        self._refresh_conn_bar()
        self._start_poll()
        self._start_conn_refresh()
        self._start_prop_fetch()
        if self._sat_config.show:
            self._show_sat_panel(True)
        if self._rig is not None and self._rig_config is not None and self._rig_config.sync_clock:
            self._run_clock(self._clock.check_at_startup)
        self.query_one("#cmd-input", Input).focus()

    def on_rig_command_panel_control_changed(self, msg: RigCommandPanel.ControlChanged) -> None:
        """Keep _last_controls in sync when a panel button changes a level/func."""
        self._last_controls[msg.key] = msg.value

    def _wire_dw_log(self) -> None:
        """Forward new DirewolfBuffer pushes to the RichLog widget."""
        dw_log = self.query_one("#dw-log", RichLog)

        def _forward(ts: str, tag: str, line: str) -> None:
            self.call_from_thread(self._write_dw_line, dw_log, ts, tag, line)
            if tag == "packet":
                self.call_from_thread(self._update_dw_title)

        if self._dw_buffer is not None:
            self._dw_buffer._forward.append(_forward)
        # Also replace launcher callback so future output goes directly here
        if self._dw_launcher is not None:
            orig = self._dw_launcher.stderr_callback

            def _combined(raw: str) -> None:
                if orig:
                    orig(raw)  # still pushes to _dw_buffer (classification + count)

            self._dw_launcher.stderr_callback = _combined

    def _wire_rigctld_log(self) -> None:
        if self._rigctld_buffer is None:
            return

        def _forward(ts: str, tag: str, line: str) -> None:
            logger.debug("rigctld: {}", line)

        self._rigctld_buffer._forward.append(_forward)

    @staticmethod
    def _write_dw_line(log: RichLog, ts: str, tag: str, line: str) -> None:
        ts_style, line_style = _DW_STYLES.get(tag, ("dim", "white"))
        txt = Text(overflow="fold")
        txt.append(f" {ts} ", style=ts_style)
        txt.append(line, style=line_style)
        log.write(txt)

    # ── Title management ─────────────────────────────────────────────────────

    def _update_title(self) -> None:
        parts = ["rigtop"]
        if self._rig_name:
            parts.append(self._rig_name)
        self.title = "  ".join(parts)
        badges = []
        if self._aprs_active:
            detail = " IG" if self._aprs_is else (" RF" if self._dw_running else "")
            badges.append(f"Mode: APRS{detail}")
        elif self._packet_active:
            badges.append("Mode: PACKET")
        elif self._dw_running and not self._sat.holds_modem:
            # DW running without a named mode (e.g. :dw aprs used directly)
            cfg = (self._dw_launcher.active_config or "") if self._dw_launcher else ""
            profile = cfg.replace("direwolf-", "").replace(".conf", "").upper()
            badges.append(f"Mode: {profile}" if profile else "DW")
        if self._sat.state is TrackState.TRACKING:
            badges.append("SAT")
        if self._wd_release_failed:
            badges.append("⚠ PTT RELEASE FAILED")
        elif self._wd_rekeying:
            badges.append("⚠ RE-KEYING")
        elif self._wd_tripped:
            badges.append("⚠ WATCHDOG")
        self.sub_title = "  ".join(badges)

    def _update_dw_title(self) -> None:
        pkts = self._dw_buffer.packet_count if self._dw_buffer else 0
        if self._modem_name == "Graywolf" and self._dw_client is not None:
            pkts = self._dw_client.rx_count  # its log lines are not one per packet
        cfg = self._dw_launcher.active_config or "—" if self._dw_launcher else "—"
        state = "running" if (self._dw_launcher and self._dw_launcher.running) else "stopped"
        dw_log = self.query_one("#dw-log", RichLog)
        dw_log.border_title = f"{self._modem_name}  {state} ({cfg})  {pkts} pkts"

    # ── Poll loop ────────────────────────────────────────────────────────────

    @work(thread=True, exclusive=True, name="poll")
    def _start_poll(self) -> None:
        worker = get_current_worker()
        while not worker.is_cancelled:
            try:
                data = self._do_poll()
                self.call_from_thread(self._apply_data, data)
            except Exception as e:
                if "not running" in str(e).lower():
                    break
                logger.warning("Poll error: {}", e)
                try:
                    self.call_from_thread(self._show_conn_error, str(e))
                except Exception:
                    break
                _time.sleep(5)
                try:
                    if self._rig is not None and self._rig.reconnect() is True:
                        self.call_from_thread(self._show_revived)
                except Exception:
                    pass
            _time.sleep(self._interval)

    @work(thread=False, exclusive=False, name="conn-refresh")
    async def _start_conn_refresh(self) -> None:
        """Periodically refresh the connection bar (slower than poll)."""
        import asyncio

        while True:
            await asyncio.sleep(2.0)
            self._refresh_conn_bar()

    def _start_prop_fetch(self) -> None:
        """Fetch propagation data on startup and every 15 minutes, in the background.

        A daemon thread, not a Textual thread worker: asyncio waits up to 300 s for workers
        when the app exits, which would delay the PTT release and stopping rigctld.
        """
        threading.Thread(target=self._prop_fetch_loop, name="prop-fetch", daemon=True).start()

    def _prop_fetch_loop(self) -> None:
        _PROP_INTERVAL = 900  # seconds
        while True:
            data = _fetch_propagation()
            if not self.is_running:
                return
            try:
                self.call_from_thread(self._show_propagation, data)
            except Exception as e:
                if not self.is_running:
                    return  # the app ended while this was on its way
                logger.warning("Propagation panel update failed: {}", e)
            _time.sleep(_PROP_INTERVAL)

    def _show_propagation(self, data: dict | None) -> None:
        self.query_one(PropagationPanel).render_data(data)

    def _pick_position(self, rig) -> tuple[Position | None, str]:
        """Best position: rig GPS, then the gps2ip fallback, then the static position.

        Same order as ``rigtop.app.resolve_position`` (sinks must not import ``rigtop.app``:
        circular import), plus the throttled gps2ip reconnect the TUI needs. Keep the two in
        step. The source is "none" when there is no rig and no other source has a fix. It only
        reads: the caller hands the rig's own answer on (``_offer_rig_fix``).
        """
        pos = rig.get_position() if rig is not None else None
        gps_src = "rig" if rig is not None else "none"
        if pos is None and self._gps_fallback:
            if not self._gps_fallback.connected:
                now = _time.monotonic()
                if now >= self._gps_reconnect_after:
                    self._gps_reconnect_after = now + 30.0
                    self._gps_fallback.reconnect(timeout=2.0)
            try:
                pos = self._gps_fallback.get_position()
                gps_src = "fallback"
            except Exception:
                pass
        if pos is None and self._static_pos:
            pos = self._static_pos
            gps_src = "static"
        return pos, gps_src

    def _offer_rig_fix(self, pos: Position | None, gps_src: str) -> None:
        """Tell the aprsd rig-fix poster what the rig itself answered (never a fallback)."""
        if self._rig_fix is not None:
            self._rig_fix.offer(rig_own_fix(pos, gps_src))

    @staticmethod
    def _position_result(pos: Position | None, gps_src: str, source_label: str) -> dict:
        """The position part of a poll result, shared by the rig and no-rig polls."""
        result: dict = {"pos": pos, "gps_src": gps_src, "source_label": source_label}
        if pos is not None:
            result["grid"] = maidenhead(pos.lat, pos.lon)
            result["location"] = _zone_lookup(pos.lat, pos.lon)
        return result

    def _do_poll_no_rig(self) -> dict:
        """Poll for a radio without CAT: position only, no PTT, frequency or meters."""
        pos, gps_src = self._pick_position(None)
        self._offer_rig_fix(pos, gps_src)
        return self._position_result(pos, gps_src, "no-rig")

    def _do_poll(self) -> dict:
        rig = self._rig
        if rig is None:
            return self._do_poll_no_rig()
        wd_data: dict = {}
        # PTT first: the watchdog must see every poll, even if later reads fail.
        try:
            raw_ptt = rig.get_ptt()
        except OSError:
            # Comms lost: keep the TX clock running (and try to release) while
            # the poll loop reports the error.
            self._wd.update(None, rig, wd_data)
            self.call_from_thread(self._apply_wd_state, wd_data)
            raise
        wd_data["ptt"] = raw_ptt
        self._wd.update(raw_ptt, rig, wd_data)
        if wd_data.get("wd_event"):
            # Push alerts now: a later read may fail and discard this poll's result.
            self.call_from_thread(self._apply_wd_state, dict(wd_data))
            wd_data["wd_event"] = None  # already notified; _apply_data must not repeat it
        pos, gps_src = self._pick_position(rig)
        self._offer_rig_fix(pos, gps_src)
        result = self._position_result(pos, gps_src, str(rig))

        # Optional reads: one slow answer must not discard the whole poll.
        mode, passband = optional_read(rig.get_mode_and_passband, default=(None, None))
        result["freq"] = optional_read(rig.get_frequency)
        result["mode"] = mode
        result["passband"] = passband
        result.update(wd_data)

        if self._meters_enabled:
            m: dict[str, float] = {}
            strength = optional_read(rig.get_strength)
            if strength is not None:
                m["STRENGTH"] = strength
            m.update(rig.get_meters(levels=["ALC", "SWR", "RFPOWER_METER", "COMP_METER"]))
            rfpower = optional_read(rig.get_level, "RFPOWER")
            if rfpower is not None:
                m["RFPOWER"] = rfpower
            result["meters"] = m

        # Read control levels and functions every 5th poll (they change rarely)
        self._ctrl_poll_n = (self._ctrl_poll_n + 1) % 5
        if self._ctrl_poll_n == 0:
            # On a timeout keep the last known value instead of blanking the control.
            last = self._last_controls
            controls = {
                lvl: optional_read(rig.get_level, lvl, default=last.get(lvl)) for lvl in _CTRL_ALL
            }
            for func in ("NB", "NR"):
                val = optional_read(rig.get_func, func)
                if val is not None:
                    controls[func] = 1.0 if val else 0.0
                elif last.get(func) is not None:
                    controls[func] = last[func]
            result["controls"] = controls

        if self._has_filters and raw_ptt is False:
            self._poll_filter(rig, (mode, passband))
        return result

    def _poll_filter(self, rig, seen: tuple) -> None:
        """Read FIL1-3 every 5th poll, or when mode or width changed (poll thread)."""
        now = _time.monotonic()
        if now < self._fil_retry_at or (self._ctrl_poll_n and seen == self._fil_seen):
            return
        found = optional_read(rig.get_filter)
        if found is not None:
            self._fil, self._fil_seen, self._fil_misses = found.number, seen, 0
            return
        self._fil_misses += 1
        if self._fil_misses >= 3:  # each unanswered question holds up the poll loop
            self._fil, self._fil_misses, self._fil_retry_at = None, 0, now + 60
            logger.warning("No answer about FIL1-3, asking again in 60 s. {}", _CIV_HINT)

    def _apply_wd_state(self, data: dict) -> None:
        """Reflect watchdog flags from a poll result and raise alerts (UI thread)."""
        tripped = bool(data.get("wd_tripped"))
        failed = bool(data.get("wd_release_failed"))
        rekeying = bool(data.get("wd_rekeying"))
        changed = (
            tripped != self._wd_tripped
            or failed != self._wd_release_failed
            or rekeying != self._wd_rekeying
        )
        self._wd_tripped = tripped
        self._wd_release_failed = failed
        self._wd_rekeying = rekeying
        if changed:
            self._update_title()
        event = data.get("wd_event")
        if event == "released":
            self._tx_hold_until = 0.0  # PTT verified off: don't paint the hold as TX
            self.notify(
                "TX watchdog — PTT forced OFF (radio confirmed in RX)",
                title="⚠ Watchdog",
                severity="error",
            )
        elif event == "release_failed":
            self.notify(
                "TX watchdog — PTT release NOT confirmed, radio may still be transmitting. "
                "Retrying; check the radio.",
                title="⚠ Watchdog",
                severity="error",
                timeout=30,
            )
        elif event == "rekeying":
            self.notify(
                "TX watchdog — the radio keeps re-keying right after PTT release. "
                "Check the radio and other software.",
                title="⚠ Watchdog",
                severity="error",
                timeout=30,
            )

    def _apply_data(self, data: dict) -> None:
        pos: Position | None = data.get("pos")
        grid: str = data.get("grid", "")
        freq = data.get("freq")
        mode = data.get("mode")
        passband = data.get("passband")
        ptt: bool | None = data.get("ptt")
        meters: dict[str, float] = data.get("meters") or {}
        gps_src: str = data.get("gps_src", "")
        source_label: str = data.get("source_label", "")
        location: dict | None = data.get("location")
        if pos is not None:
            self._sat.position = pos  # keeps the last known one when the GPS drops out

        # Watchdog state/alerts (the watchdog itself ran on the poll thread)
        self._apply_wd_state(data)

        # TX hold (display only)
        mono = _time.monotonic()
        if ptt is True:
            self._tx_hold_meters = dict(meters)
            self._tx_hold_until = mono + 3.0
        elif ptt is False and mono < self._tx_hold_until:
            ptt = True
            meters = self._tx_hold_meters

        # Snapshot for :info
        self._last_info = {
            "source": source_label,
            "freq": freq or "",
            "mode": mode or "",
            "grid": grid,
            "gps": gps_src,
            "cq": location.get("cq", "") if location else "",
            "iaru": location.get("iaru", "") if location else "",
        }

        # Update widgets
        self.query_one(RigPanel).render_data(
            freq,
            mode,
            passband,
            ptt,
            meters,
            self._rig_name,
            self._wd_tripped,
            has_cat=self._rig is not None,
        )
        aprsis_sinks = [s for s in self._sinks if type(s).__name__ == "AprsIsSink"]
        dw_active = self._dw_launcher is not None and self._dw_launcher.running
        if aprsis_sinks or dw_active:
            # Beacon enabled = user intent (not _beacon_disabled).
            # Connection state is shown separately in the Connections pane.
            beacon_enabled = not self._beacon_disabled
        else:
            beacon_enabled = None
        self.query_one(StationPanel).render_data(
            pos,
            grid,
            gps_src,
            self._start_time,
            location,
            beacon_enabled,
        )

        # Update traffic / messages panes when APRS or packet mode is active
        if self._aprs_active or self._packet_active:
            mode_label = "APRS Traffic" if self._aprs_active else "Packet Traffic"
            self.query_one(AprsPanel).render_data(self._aprs_buffer, title=mode_label)
            self.query_one(MsgPanel).render_data(self._msg_buffer)

        # Update rig control panel
        if "controls" in data:
            self._last_controls = data["controls"]
        if self._rig is not None:
            self.query_one(RigControlPanel).render_data(self._last_controls)
            panel = self.query_one(RigCommandPanel)
            panel.render_data(freq, mode, self._last_controls)
            panel.show_filter(self._fil, passband)
        # Only feed the waterfall during RX — S-meter is meaningless while TX
        self.query_one(WaterfallPanel).push(None if ptt else meters.get("STRENGTH"))

        # Update IS badge
        aprs_is_connected = any(
            type(s).__name__ == "AprsIsSink" and s.connected for s in self._sinks
        )
        if aprs_is_connected != self._aprs_is:
            self._aprs_is = aprs_is_connected
            self._update_title()

        # DW running badge — update on state change OR config change
        dw_now = self._dw_launcher is not None and self._dw_launcher.running
        dw_cfg = (self._dw_launcher.active_config or "") if self._dw_launcher else ""
        if dw_now != self._dw_running or dw_cfg != self._dw_active_config:
            self._dw_running = dw_now
            self._dw_active_config = dw_cfg
            self._update_title()
            self._update_dw_title()
            dw_log = self.query_one("#dw-log", RichLog)
            dw_log.styles.border = ("round", "green" if dw_now else "grey")

        # Also call send() on peer sinks (nmea, wsjtx, aprsis, etc.)
        if pos is not None:
            extras = {
                "source_label": source_label,
                "gps_src": gps_src,
                "freq": freq,
                "mode": mode,
                "passband": passband,
                "ptt": ptt,
                "meters": meters,
            }
            for sink in self._sinks:
                if not getattr(sink, "tui", False):
                    try:
                        sink.send(pos, grid, **extras)
                    except Exception as e:
                        logger.warning("Sink {} error: {}", sink, e)

    def _refresh_conn_bar(self) -> None:
        self.query_one(ConnectionBar).render_data(
            self._sinks, self._dw_launcher, self._dw_client, self._rig
        )

    def _show_revived(self) -> None:
        self.notify(
            "It had stopped and was started again. WSJT-X and other programs that use the radio"
            " through it may have to reconnect.",
            title="rigctld",
            severity="warning",
            timeout=20,
        )

    def _show_conn_error(self, msg: str) -> None:
        who = "rigctld" if self._rig is not None else "position source"
        self.notify(f"{who}: {msg}", title="Connection error", severity="warning")

    # ── Command execution ────────────────────────────────────────────────────

    def _commands(self) -> dict[str, Callable[[list[str]], None]]:
        return {
            "aprs": self._cmd_aprs,
            "aprsis": self._cmd_aprsis,
            "packet": self._cmd_packet,
            "wsjtx": self._cmd_wsjtx,
            "nmea": self._cmd_nmea,
            "gpsd": self._cmd_gpsd,
            "civ": self._cmd_civ,
            "data": self._cmd_data,
            "dw": self._cmd_dw,
            "modem": self._cmd_dw,
            "beacon": self._cmd_beacon,
            "vol": self._cmd_vol,
            "rf": self._cmd_rf,
            "sql": self._cmd_sql,
            "mic": self._cmd_mic,
            "pwr": self._cmd_pwr,
            "att": self._cmd_att,
            "pre": self._cmd_pre,
            "freq": self._cmd_freq,
            "mode": self._cmd_mode,
            "msg": self._cmd_msg,
            "send": self._cmd_msg,
            "info": lambda _: self._cmd_info(),
            "help": lambda _: self._cmd_help(),
            "gps": lambda _: self.action_gps_picker(),
            "sat": self._cmd_sat,
            "clock": self._cmd_clock,
            "fil": self._cmd_fil,
            "width": self._cmd_width,
            "scan": lambda _: self._cmd_scan(),
            "q": lambda _: self.action_quit(),
            "quit": lambda _: self.action_quit(),
        }

    def execute_command(self, raw: str) -> None:
        # A leading ":" is optional (":msg ..." as in the README, vi style).
        parts = raw.strip().removeprefix(":").split()
        if not parts:
            return
        cmd, args = parts[0].lower(), parts[1:]
        dispatch = self._commands()
        fn = dispatch.get(cmd)
        if args and cmd in _BLOCKED_BY_SATELLITE and self._sat.holds_modem:
            self.notify(
                f":{cmd} would retune the rig or start the modem: :sat off first",
                title="Satellites",
                severity="warning",
            )
            return
        if fn:
            try:
                fn(args)
            except OSError as e:  # ConnectionError / TimeoutError from rigctld
                self.notify(f"rigctld: {e}", title="Rig error", severity="error")
        else:
            self.notify(f"Unknown command: {escape(cmd)}", severity="warning")

    # ── Command helpers ──────────────────────────────────────────────────────

    def _find_aprs_sinks(self) -> list:
        names = {"AprsIsSink", "NmeaSink"}
        return [s for s in self._sinks if type(s).__name__ in names and getattr(s, "enabled", True)]

    def _cmd_aprs(self, args: list[str]) -> None:
        sinks = self._find_aprs_sinks()
        if not sinks:
            self.notify("No APRS sinks configured", severity="warning")
            return
        if not args:
            parts = [f"{s}={'ON' if s.connected else 'OFF'}" for s in sinks]
            self.notify(f"APRS: {', '.join(parts)}")
            return
        action = args[0].lower()
        if action == "on":
            if self._rig is not None:
                try:
                    self._saved_freq = int(self._rig.get_frequency() or 0) or None
                except ValueError, TypeError:
                    self._saved_freq = None
                self._saved_mode = self._rig.get_mode()
            qsy: list[str] = []
            freq_rejected = False
            if self._rig and self._aprs_config:
                if self._aprs_config.freq > 0:
                    if self._rig.set_freq(int(self._aprs_config.freq * 1e6)):
                        qsy.append(f"{self._aprs_config.freq:.3f} MHz")
                    else:
                        freq_rejected = True  # e.g. an HF rig: leave its mode alone too
                if self._aprs_config.qsy_mode and not freq_rejected:
                    if self._rig.set_mode(self._aprs_config.qsy_mode):
                        qsy.append(self._aprs_config.qsy_mode)
            for s in sinks:
                if not s.connected:
                    s.start()
                if self._beacon_disabled:
                    s._beacon_enabled = False
            self._aprs_active = True
            self._update_title()
            self.query_one("#aprs-row").display = True
            self.query_one(AprsPanel).render_data(self._aprs_buffer)
            self.query_one(MsgPanel).render_data(self._msg_buffer)
            self._start_direwolf("aprs")
            msg = "APRS ON"
            if freq_rejected:
                msg += f" (rig did not accept {self._aprs_config.freq:.3f} MHz: mode unchanged)"
                self.notify(msg, title="APRS", severity="warning")
                return
            if qsy:
                msg += f" ({', '.join(qsy)})"
            elif self._rig is None and self._aprs_config and self._aprs_config.freq > 0:
                msg += f" (no CAT: tune the radio to {self._aprs_config.freq:.3f} MHz yourself)"
                self.notify(msg, title="APRS", severity="warning")
                return
            self.notify(msg, title="APRS")
        elif action == "off":
            for s in sinks:
                s.close()
            self._aprs_active = False
            self._update_title()
            self.query_one("#aprs-row").display = False
            restored: list[str] = []
            if self._rig:
                if self._saved_freq:
                    if self._rig.set_freq(self._saved_freq):
                        restored.append(f"{self._saved_freq / 1e6:.6f} MHz")
                    self._saved_freq = None
                if self._saved_mode:
                    if self._rig.set_mode(self._saved_mode):
                        restored.append(self._saved_mode)
                    self._saved_mode = None
            self._stop_direwolf()
            msg = "APRS OFF"
            if restored:
                msg += f" — restored {', '.join(restored)}"
            self.notify(msg, title="APRS")
        else:
            self.notify("Usage: aprs [on|off]", severity="warning")

    def _cmd_packet(self, args: list[str]) -> None:
        cfg = self._packet_config
        if cfg is None:
            self.notify("No [bbs] config section", severity="warning")
            return
        if not cfg.enabled:
            self.notify("[bbs] disabled — set enabled = true to use :packet on", severity="warning")
            return
        if not args:
            state = "ON" if self._packet_active else "OFF"
            self.notify(f"Packet: {state}  ({cfg.freq:.3f} MHz {cfg.mode})")
            return
        action = args[0].lower()
        if action == "on":
            qsy = []
            freq_rejected = False
            if self._rig:
                if not self._packet_active:
                    try:
                        self._saved_freq = int(self._rig.get_frequency() or 0) or None
                    except ValueError, TypeError:
                        self._saved_freq = None
                    self._saved_mode = self._rig.get_mode()
                if self._rig.set_freq(int(cfg.freq * 1e6)):
                    qsy.append(f"{cfg.freq:.3f} MHz")
                else:
                    freq_rejected = True  # e.g. an HF rig: leave its mode alone too
                if not freq_rejected and self._rig.set_mode(cfg.mode):
                    qsy.append(cfg.mode)
            self._packet_active = True
            self._update_title()
            self.query_one("#aprs-row").display = True
            self.query_one(AprsPanel).render_data(self._aprs_buffer, title="Packet Traffic")
            self.query_one(MsgPanel).render_data(self._msg_buffer)
            self._start_direwolf("packet")
            if self._rig is None:
                self.notify(
                    f"Packet ON (no CAT: tune the radio to {cfg.freq:.3f} MHz {cfg.mode} yourself)",
                    title="Packet",
                    severity="warning",
                )
                return
            if freq_rejected:
                self.notify(
                    f"Packet ON (rig did not accept {cfg.freq:.3f} MHz: mode unchanged)",
                    title="Packet",
                    severity="warning",
                )
                return
            self.notify(f"Packet ON ({', '.join(qsy)})", title="Packet")
        elif action == "off":
            restored = []
            if self._rig:
                if self._saved_freq:
                    if self._rig.set_freq(self._saved_freq):
                        restored.append(f"{self._saved_freq / 1e6:.6f} MHz")
                    self._saved_freq = None
                if self._saved_mode:
                    if self._rig.set_mode(self._saved_mode):
                        restored.append(self._saved_mode)
                    self._saved_mode = None
            self._packet_active = False
            self._update_title()
            if not self._aprs_active:
                self.query_one("#aprs-row").display = False
            self._stop_direwolf()
            msg = "Packet OFF"
            if restored:
                msg += f" — restored {', '.join(restored)}"
            self.notify(msg, title="Packet")
        else:
            self.notify("Usage: packet [on|off]", severity="warning")

    _ACTIVE_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"ready", "open", "listening", "receiving"}
    )

    def _sink_is_active(self, sink) -> bool:
        """Return True if sink is currently running, using connections() or connected."""
        if hasattr(sink, "connections"):
            conns = sink.connections()
            return bool(conns and conns[0].get("status") in self._ACTIVE_STATUSES)
        return bool(getattr(sink, "connected", False))

    def _cmd_sink_toggle(self, sink_type: str, label: str, args: list[str]) -> None:
        """Generic on/off toggle for a single-instance sink."""
        sinks = [s for s in self._sinks if type(s).__name__ == sink_type]
        if not sinks:
            key = sink_type.replace("Sink", "").lower()
            self.notify(
                f'{label} not in config — add [[sinks]] type = "{key}" to rigtop.toml',
                severity="warning",
            )
            return
        sink = sinks[0]
        if not args:
            conns = sink.connections() if hasattr(sink, "connections") else []
            status = conns[0].get("status", "?") if conns else "?"
            self.notify(f"{label}: {status}")
            return
        action = args[0].lower()
        if action == "on":
            if self._sink_is_active(sink):
                self.notify(f"{label} already running")
                return
            try:
                sink.start()
                self.notify(f"{label} ON", title=label)
            except Exception as e:
                self.notify(str(e), title=f"{label} error", severity="error")
        elif action == "off":
            sink.close()
            self.notify(f"{label} OFF", title=label)
        else:
            self.notify(f"Usage: {label.lower()} [on|off]", severity="warning")

    def _cmd_wsjtx(self, args: list[str]) -> None:
        self._cmd_sink_toggle("WsjtxSink", "WSJT-X", args)

    def _cmd_nmea(self, args: list[str]) -> None:
        sinks = [s for s in self._sinks if type(s).__name__ == "NmeaSink"]
        if not sinks:
            self.notify("No nmea sink configured", severity="warning")
            return
        if not args:

            def _id(s) -> str:
                return s.name or s.device or f"{s.host}:{s.port}"

            parts = [f"{_id(s)}={'ON' if self._sink_is_active(s) else 'OFF'}" for s in sinks]
            self.notify(f"NMEA: {', '.join(parts)}")
            return
        action = args[0].lower()
        if action == "on":
            for s in sinks:
                if not self._sink_is_active(s):
                    s.start()
            self.notify(f"NMEA ON ({len(sinks)} sink{'s' if len(sinks) > 1 else ''})")
        elif action == "off":
            for s in sinks:
                s.close()
            self.notify(f"NMEA OFF ({len(sinks)} sink{'s' if len(sinks) > 1 else ''})")
        else:
            self.notify("Usage: nmea [on|off]", severity="warning")

    def _cmd_gpsd(self, args: list[str]) -> None:
        self._cmd_sink_toggle("GpsdSink", "gpsd", args)

    def _cmd_aprsis(self, args: list[str]) -> None:
        self._cmd_sink_toggle("AprsIsSink", "APRS-IS", args)

    def _cmd_civ(self, args: list[str]) -> None:
        if self._rig is None and args[:1] == ["on"]:
            # The proxy would open its own rigctld connection, possibly to another radio's.
            self.notify("No rig (no CAT control): CI-V proxy not started", severity="error")
            return
        self._cmd_sink_toggle("CivProxySink", "CI-V", args)

    _DATA_MODE_MAP: ClassVar[dict[str, str]] = {
        "FM": "PKTFM",
        "USB": "PKTUSB",
        "LSB": "PKTLSB",
    }
    _DATA_MODE_REVERSE: ClassVar[dict[str, str]] = {v: k for k, v in _DATA_MODE_MAP.items()}

    def _cmd_data(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No rig connection", severity="error")
            return
        if not args:
            self.notify("Usage: data [on|off]", severity="warning")
            return
        action = args[0].lower()
        mode = self._rig.get_mode() or ""
        if action == "on":
            target = self._DATA_MODE_MAP.get(mode)
            if target is None:
                self.notify(f"No data mode for {mode}", severity="warning")
                return
            if self._rig.set_mode(target):
                self.notify(f"Data mode ON → {target}")
            else:
                self.notify(f"Failed to set {target}", severity="error")
        elif action == "off":
            base = self._DATA_MODE_REVERSE.get(mode)
            if base is None:
                self.notify(f"{mode} is not a data mode", severity="warning")
                return
            if self._rig.set_mode(base):
                self.notify(f"Data mode OFF → {base}")
            else:
                self.notify(f"Failed to set {base}", severity="error")
        else:
            self.notify("Usage: data [on|off]", severity="warning")

    def _cmd_dw(self, args: list[str]) -> None:
        lnchr = self._dw_launcher
        if lnchr is None:
            self.notify(
                f"{self._modem_name}: no install_path set, so rigtop does not start it",
                severity="warning",
            )
            return
        if not args:
            state = "running" if lnchr.running else "stopped"
            cfg = lnchr.active_config or "—"
            self.notify(f"{self._modem_name}: {state} ({cfg})")
            return
        self._start_direwolf(args[0].lower())

    def _cmd_beacon(self, args: list[str]) -> None:
        aprsis_sinks = [
            s
            for s in self._sinks
            if type(s).__name__ == "AprsIsSink" and getattr(s, "enabled", True)
        ]
        dw_active = self._dw_launcher is not None and self._dw_launcher.running

        if not args:
            if aprsis_sinks:
                sink = aprsis_sinks[0]
                active = sink._beacon_enabled and sink.connected
                state = "ON" if active else ("READY" if sink._beacon_enabled else "OFF")
                self.notify(f"Beacon: {state}  (interval {sink._interval}s)")
            elif dw_active:
                state = "OFF" if self._beacon_disabled else "ON"
                self.notify(f"Beacon: {state}  (RF via {self._rf_beacon})")
            else:
                self.notify(
                    f"Beacon: no APRS-IS sink or {self._modem_name} active", severity="warning"
                )
            return

        action = args[0].lower()
        if action == "on":
            self._beacon_disabled = False
            for s in aprsis_sinks:
                s._beacon_enabled = True
            if dw_active:
                self._restart_direwolf_for_beacon(enabled=True)
            parts = []
            if aprsis_sinks:
                parts.append("APRS-IS")
            if dw_active:
                parts.append(f"RF ({self._rf_beacon})")
            label = " + ".join(parts) if parts else "beaconing"
            self.notify(f"Beacon ON — {label}", title="Beacon")
        elif action == "off":
            self._beacon_disabled = True
            for s in aprsis_sinks:
                s._beacon_enabled = False
            if dw_active:
                self._restart_direwolf_for_beacon(enabled=False)
            self.notify("Beacon OFF — position not transmitted", title="Beacon")
        else:
            self.notify("Usage: beacon [on|off]", severity="warning")

    # ── Rig control commands ──────────────────────────────────────────────────

    def _set_pct_level(self, level: str, label: str, args: list[str]) -> None:
        """Helper for 0-100% level commands (vol, rf, sql, mic, pwr)."""
        if self._rig is None:
            self.notify("No rig (no CAT control)", severity="error")
            return
        if not args:
            val = self._rig.get_level(level)
            if val is not None:
                self.notify(f"{label}: {val * 100:.0f}%")
            else:
                self.notify(f"{label}: not supported by this rig", severity="warning")
            return
        try:
            pct = float(args[0])
            if not 0 <= pct <= 100:
                raise ValueError
        except ValueError:
            self.notify(f"Usage: {label.lower()} 0–100", severity="warning")
            return
        new_val = round(pct / 100, 2)
        if self._rig.set_level(level, new_val):
            self.notify(f"{label}: {pct:.0f}%")
            self._last_controls[level] = new_val
            self.query_one(RigControlPanel).render_data(self._last_controls)
        else:
            self.notify(f"{label}: set failed", severity="error")

    def _cmd_vol(self, args: list[str]) -> None:
        self._set_pct_level("AF", "Vol", args)

    def _cmd_rf(self, args: list[str]) -> None:
        self._set_pct_level("RF", "RF", args)

    def _cmd_sql(self, args: list[str]) -> None:
        self._set_pct_level("SQL", "SQL", args)

    def _cmd_mic(self, args: list[str]) -> None:
        self._set_pct_level("MICGAIN", "Mic", args)

    def _cmd_pwr(self, args: list[str]) -> None:
        self._set_pct_level("RFPOWER", "Pwr", args)

    def _cmd_att(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No rig (no CAT control)", severity="error")
            return
        if not args:
            val = self._rig.get_level("ATT")
            if val is None:
                self.notify("ATT: not supported by this rig", severity="warning")
            else:
                self.notify(f"ATT: {int(val)} dB" if val > 0 else "ATT: off")
            return
        arg = args[0].lower()
        db = 0 if arg == "off" else None
        if db is None:
            try:
                db = int(arg)
            except ValueError:
                self.notify("Usage: att [off|0|6|12|18]", severity="warning")
                return
        if self._rig.set_level("ATT", float(db)):
            self.notify(f"ATT: {db} dB" if db else "ATT: off")
            self._last_controls["ATT"] = float(db)
            self.query_one(RigControlPanel).render_data(self._last_controls)
            freq = self._last_info.get("freq")
            mode = self._last_info.get("mode")
            self.query_one(RigCommandPanel).render_data(freq, mode, self._last_controls)
        else:
            self.notify("ATT: set failed", severity="error")

    def _cmd_pre(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No rig (no CAT control)", severity="error")
            return
        if not args:
            val = self._rig.get_level("PREAMP")
            if val is None:
                self.notify("Pre: not supported by this rig", severity="warning")
            else:
                self.notify(f"Pre: {int(val)} dB" if val > 0 else "Pre: off")
            return
        arg = args[0].lower()
        db = {"off": 0, "on": 10}.get(arg)
        if db is None:
            try:
                db = int(arg)
            except ValueError:
                self.notify("Usage: pre [off|on|0|10|20]", severity="warning")
                return
        if self._rig.set_level("PREAMP", float(db)):
            self.notify(f"Pre: {db} dB" if db else "Pre: off")
            self._last_controls["PREAMP"] = float(db)
            self.query_one(RigControlPanel).render_data(self._last_controls)
            freq = self._last_info.get("freq")
            mode = self._last_info.get("mode")
            self.query_one(RigCommandPanel).render_data(freq, mode, self._last_controls)
        else:
            self.notify("Pre: set failed", severity="error")

    def _cmd_freq(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No rig", severity="error")
            return
        if not args:
            f = self._rig.get_frequency()
            if f:
                self.notify(f"Freq: {float(f) / 1e6:.6f} MHz")
            return
        raw = args[0].replace(",", ".")
        try:
            val = float(raw)
            if val < 1_000:
                hz = int(val * 1_000_000)  # MHz  e.g. 144.800
            elif val < 1_000_000:
                hz = int(val * 1_000)  # kHz  e.g. 144800
            else:
                hz = int(val)  # Hz   e.g. 144800000
        except ValueError:
            self.notify(f"Invalid frequency: {raw}", severity="error")
            return
        if self._rig.set_freq(hz):
            self.notify(f"Freq → {hz / 1e6:.6f} MHz")
        else:
            self.notify("Failed to set frequency", severity="error")

    def _cmd_mode(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No rig", severity="error")
            return
        if not args:
            m = self._rig.get_mode()
            self.notify(f"Mode: {m or '?'}")
            return
        _ALIASES = {"PKT": "PKTUSB", "DIG": "PKTUSB", "DATA": "PKTUSB"}
        raw_mode = args[0].upper()
        if raw_mode == "SSB":
            try:
                freq_hz = int(float(self._rig.get_frequency() or 0))
            except ValueError, TypeError:
                freq_hz = 0
            raw_mode = "LSB" if freq_hz < 10_000_000 else "USB"
        mode = _ALIASES.get(raw_mode, raw_mode)
        try:
            pb = int(args[1]) if len(args) > 1 else 0
        except ValueError:
            self.notify("Usage: mode <MODE> [<width Hz>]", severity="warning", markup=False)
            return
        if self._rig.set_mode(mode, pb):
            self.notify(f"Mode → {mode}" + (f" ({pb} Hz)" if pb else ""))
        else:
            self.notify(f"Failed to set mode {mode}", severity="error")

    # ── Filters ──────────────────────────────────────────────────────────────

    def _filter_note(self, text: str, severity: str = "warning") -> None:
        self.notify(text, title="Filter", severity=severity, markup=False)

    def _rx_only(self) -> bool:
        """True when the radio is known to be receiving; otherwise says why nothing is done."""
        ptt = self._rig.get_ptt()
        if ptt is not False:
            why = "the radio is transmitting" if ptt else "PTT state unknown"
            self._filter_note(f"Not changed: {why}")
        return ptt is False

    def _read_filter(self) -> IcomFilter | None:
        now = self._rig.get_filter()
        if now is None:
            self._filter_note(f"The radio did not answer. {_CIV_HINT}", "error")
        return now

    def _show_filter(self, accepted: bool = True) -> None:
        """Tell what the radio uses now, read back from it."""
        now = self._read_filter()
        if now is None:
            return
        width = self._rig.get_filter_width(now)
        self._fil = now.number
        self.query_one(RigCommandPanel).show_filter(now.number, width)
        text = f"FIL{now.number}" + (f", {width} Hz" if width else "")
        if accepted:
            self._filter_note(text, "information")
        else:
            self._filter_note(f"The radio refused. Still {text}", "error")

    def _cmd_fil(self, args: list[str]) -> None:
        if self._rig is None:
            self._filter_note("No CAT: choose the filter on the radio")
        elif not self._has_filters:
            self._filter_note("FIL1-3 can only be chosen on an IC-7300 or IC-705. Try :width")
        elif not args:
            self._show_filter()
        elif len(args) > 1 or args[0] not in ("1", "2", "3"):
            self._filter_note("Usage: fil [1|2|3]")
        elif self._rx_only() and (now := self._read_filter()) is not None:
            self._show_filter(self._rig.set_filter(now, int(args[0])))

    @on(Button.Pressed, "#fil-btn")
    def _next_filter(self) -> None:
        self.execute_command(f"fil {(self._fil or 0) % 3 + 1}")

    def _cmd_width(self, args: list[str]) -> None:
        if self._rig is None:
            self._filter_note("No CAT: set the width on the radio")
            return
        if len(args) > 1 or (args and not (args[0].isascii() and args[0].isdigit())):
            self._filter_note("Usage: width [<Hz>], for example width 500")
            return
        if not self._has_filters:
            self._width_by_hamlib(int(args[0]) if args else None)
            return
        if not args:
            self._show_filter()
            return
        if not self._rx_only() or (now := self._read_filter()) is None:
            return
        limits, hz = now.width_limits, int(args[0])
        if limits is None:
            self._filter_note("The width is fixed in this mode. Use :fil 1, 2 or 3")
        elif not limits[0] <= hz <= limits[1]:
            self._filter_note(f"The width can be {limits[0]} to {limits[1]} Hz in this mode")
        else:
            self._show_filter(self._rig.set_filter_width(now, hz))

    def _width_by_hamlib(self, hz: int | None) -> None:
        mode, width = self._rig.get_mode_and_passband()
        if hz is None:
            self._filter_note(f"{width} Hz" if width else "Width unknown", "information")
        elif not mode or not hz:
            self._filter_note("Mode unknown" if hz else "Usage: width [<Hz>]")
        elif self._rx_only():
            if self._rig.set_mode(mode, hz):
                self._filter_note(f"Asked for {hz} Hz in {mode}", "information")
            else:
                self._filter_note("The radio did not accept that width", "error")

    def _cmd_msg(self, args: list[str]) -> None:
        if len(args) < 2:
            self.notify("Usage: msg <CALL> <text>", severity="warning")
            return
        if self._aprsd_send is not None:
            # aprsd owns the radio route; it reports the real outcome (and shows the
            # message in the panel on the next poll).
            dest, text = args[0].upper(), " ".join(args[1:])
            send = self._aprsd_send

            def _send_via_aprsd() -> None:
                result = send(dest, text)
                self.call_from_thread(
                    self.notify,
                    escape(result.text),
                    severity="information" if result.ok else "error",
                )

            threading.Thread(target=_send_via_aprsd, daemon=True).start()
            return
        if not self._aprs_active:
            self.notify("APRS not active — use :aprs on first", severity="warning")
            return
        sinks = [
            s
            for s in self._sinks
            if type(s).__name__ == "AprsIsSink" and getattr(s, "enabled", True)
        ]
        if not sinks:
            self.notify("No APRS-IS sink configured", severity="warning")
            return
        dest, text = args[0].upper(), " ".join(args[1:])
        sink = sinks[0]

        def _send() -> None:
            # send_message blocks on the socket; keep it off the UI thread.
            # It records the message in the buffer itself, with its msgno.
            msgno = sink.send_message(dest, text)
            if msgno is None:
                self.call_from_thread(
                    self.notify,
                    f"Not sent to {dest}: APRS-IS not connected or send failed",
                    severity="error",
                )
            else:
                self.call_from_thread(self.notify, f"→ {dest}: {text}")

        threading.Thread(target=_send, daemon=True).start()

    def _cmd_info(self) -> None:
        i = self._last_info
        if not i:
            self.notify("No rig data yet", severity="warning")
            return
        parts = [v for v in [i.get("source"), i.get("mode"), i.get("grid")] if v]
        if i.get("freq"):
            try:
                parts.insert(1, f"{float(i['freq']) / 1e6:.6f} MHz")
            except ValueError, TypeError:
                pass
        if i.get("cq"):
            parts.append(f"CQ {i['cq']}")
        self.notify("  ".join(parts) if parts else "No info")

    def _cmd_help(self) -> None:
        # markup=False: "[set]" would be taken for a style tag and left out
        self.notify(
            " · ".join(COMMAND_HELP.values()) + "\n':' = command line",
            title="Commands",
            timeout=8,
            markup=False,
        )

    # ── Radio clock ──────────────────────────────────────────────────────────

    def _run_clock(self, job) -> None:
        """Run *job* in a daemon thread: it can wait a minute, and must not delay the exit."""

        def _run() -> None:
            try:
                job()
            except Exception as e:
                if self.is_running:
                    logger.exception("Radio clock: {}", e)

        threading.Thread(target=_run, name="rig-clock", daemon=True).start()

    def _cmd_clock(self, args: list[str]) -> None:
        if self._rig is None:
            self.notify("No CAT: the radio clock cannot be reached", severity="warning")
        elif not args:
            self._run_clock(self._clock.show)
        elif [a.lower() for a in args] == ["set"]:
            self._run_clock(self._clock.set)
        else:
            self.notify("Usage: clock [set]", severity="warning", markup=False)

    # ── Satellites ───────────────────────────────────────────────────────────

    def _show_sat_panel(self, show: bool) -> None:
        self.query_one(SatPanel).display = show
        self.query_one(PropagationPanel).display = not show
        self._sat.visible = show
        if show:
            self._sat.start()

    def _show_satellites(self, view: SatView) -> None:
        self.query_one(SatPanel).render_data(view)
        self._update_title()

    def _cmd_sat(self, args: list[str]) -> None:
        if not args:
            self._show_sat_panel(not self.query_one(SatPanel).display)
            return
        if args[0].lower() == "off":
            if self._sat.state is TrackState.IDLE:
                self.notify("Not tracking a satellite", title="Satellites")
            self._sat.stop_tracking()
            return
        channel = self._sat.find(*args[:2])
        if channel is None:
            names = [c for c in self._sat.channels if c.sat.upper() == args[0].upper()]
            known = (
                f"{args[0].upper()} channels: {', '.join(c.name for c in names)}"
                if names
                else f"Satellites: {', '.join(dict.fromkeys(c.sat for c in self._sat.channels))}"
            )
            self.notify(known, title="Satellites", severity="warning", markup=False)
            return
        self._show_sat_panel(True)
        if self._rig is None:
            self.notify(
                f"No CAT: tune to {channel.freq:.3f} MHz {channel.mode} yourself",
                title="Satellites",
                severity="warning",
            )
            return
        self._sat.track(channel)

    def _cmd_scan(self) -> None:
        def _run() -> None:
            from rigtop.discovery import format_results, scan_lan

            results = scan_lan()
            self.call_from_thread(
                self.notify,
                format_results(results)[:200],
                "Scan",
                10,
            )

        threading.Thread(target=_run, daemon=True).start()
        self.notify("Scanning LAN…")

    # ── Modem helpers ──────────────────────────────────────────────────────────

    @property
    def _rf_beacon(self) -> str:
        return "Direwolf TBEACON" if self._modem_name == "Direwolf" else "as set up in Graywolf"

    def _modem_error(self, error: Exception) -> None:
        self.notify(
            str(error),
            title=f"{self._modem_name} error",
            severity="warning",
            timeout=10,
            markup=False,
        )

    def _foreign_graywolf(self) -> bool:
        """A Graywolf that rigtop did not start answers on the KISS port."""
        client, lnchr = self._dw_client, self._dw_launcher
        if self._modem_name != "Graywolf" or client is None or (lnchr and lnchr.running):
            return False
        return port_open(*client.address)

    # ── Direwolf helpers ─────────────────────────────────────────────────────

    def _start_direwolf(self, profile: str) -> None:
        lnchr = self._dw_launcher
        if lnchr is None:
            return
        # Source config: explicit path from toml, or the install_path convention (the launcher
        # decides, and refuses the fallback when the rig names its own profile configs).
        try:
            src = lnchr.source_config(profile)
        except FileNotFoundError as e:
            self.notify(str(e), severity="error")
            return
        if not src.is_file():
            self.notify(f"Config not found: {src}", severity="error")
            return
        self.notify(f"{self._modem_name} starting ({profile})…")
        beacon_enabled = not self._beacon_disabled

        def _do() -> None:
            try:
                with self._sat.modem_lock:
                    if self._sat.holds_modem:
                        logger.warning("Modem not switched: the rig is on a satellite")
                        return
                    lnchr.switch_config(profile, beacon_enabled=beacon_enabled)
                    if not lnchr.running:
                        lnchr.start()
            except (OSError, RuntimeError) as e:
                self.call_from_thread(self._modem_error, e)

        threading.Thread(target=_do, daemon=True).start()

    def _restart_direwolf_for_beacon(self, enabled: bool) -> None:
        """Restart the modem with its beacons on or off."""
        lnchr = self._dw_launcher
        if lnchr is None or not lnchr.running:
            return
        if self._sat.holds_modem:
            return  # receive only now; the new setting applies when it is restored
        profile = lnchr._active_profile
        if profile is None:
            return
        self.notify(f"{self._modem_name} restarting to apply beacon change…")

        def _do() -> None:
            try:
                with self._sat.modem_lock:
                    if self._sat.holds_modem:
                        return
                    lnchr.switch_config(profile, beacon_enabled=enabled)
            except Exception as e:
                self.call_from_thread(self._modem_error, e)

        threading.Thread(target=_do, daemon=True).start()

    def _stop_direwolf(self) -> None:
        lnchr = self._dw_launcher
        if lnchr and lnchr.running:
            lnchr.stop()

    # ── Textual actions ──────────────────────────────────────────────────────

    def action_quit(self) -> None:
        self.exit()

    def action_clear_input(self) -> None:
        self.query_one("#cmd-input", Input).clear()

    def action_focus_command(self) -> None:
        # ":" from anywhere moves to the command line. A focused Input consumes printable keys
        # itself, so a colon typed inside a command stays a colon.
        self.query_one("#cmd-input", Input).focus()

    def action_show_help(self) -> None:
        self._cmd_help()

    @on(PositionLine.Clicked)
    def _gps_line_clicked(self) -> None:
        self.action_gps_picker()

    def action_gps_picker(self) -> None:
        if isinstance(self.screen, PositionPicker):
            return  # already open (F2 or :gps pressed again): never stack a second one
        why = unavailable_reason(self._aprsd_position)
        if why:
            self.notify(why, title="GPS source", severity="warning", markup=False)
            return
        self.push_screen(PositionPicker(self._aprsd_position))

    @on(Input.Submitted, "#cmd-input")
    def handle_command(self, event: Input.Submitted) -> None:
        cmd = event.value.strip()
        event.input.clear()
        if cmd:
            self.execute_command(cmd)


# ── Thin PositionSink stub (kept for sink registry) ─────────────────────────


@register_sink("tui")
class TuiSink(PositionSink):
    """Sentinel sink — the real TUI is RigtopApp, started by cli.py."""

    tui = True

    def __init__(self, **kwargs) -> None:  # absorb type/enabled from SinkConfig
        pass

    def start(self) -> None:
        pass

    def send(self, pos: Position, grid: str, **kwargs) -> str | None:
        return None

    def close(self) -> None:
        pass
