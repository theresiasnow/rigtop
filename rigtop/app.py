"""Application loop: polls rig and optional GPS fallback, dispatches to sinks."""

from __future__ import annotations

import datetime
import sys
import threading
import time
from collections.abc import Callable

from loguru import logger

from rigtop.config import WatchdogConfig
from rigtop.geo import maidenhead
from rigtop.sinks import PositionSink
from rigtop.sources import GpsSource, Position, rig_own_fix
from rigtop.sources.rigctld import RigctldSource, optional_read
from rigtop.watchdog import TxWatchdog
from rigtop.zones import lookup as _zone_lookup


def _is_tui(sink: PositionSink) -> bool:
    return getattr(sink, "tui", False)


# ---------------------------------------------------------------------------
# GPS resolution
# ---------------------------------------------------------------------------


def resolve_position(
    rig: RigctldSource | None,
    gps_fallback: GpsSource | None,
    static_pos: Position | None,
) -> tuple[Position | None, str]:
    """Return the best available position and its source label."""
    if rig is not None:
        pos = rig.get_position()
        if pos is not None:
            return pos, "rig"
    if gps_fallback is not None:
        pos = gps_fallback.get_position()
        if pos is not None:
            return pos, "fallback"
    if static_pos is not None:
        return static_pos, "static"
    return None, "none"


# ---------------------------------------------------------------------------
# Meters
# ---------------------------------------------------------------------------


def collect_meters(rig: RigctldSource | None) -> dict[str, float]:
    """Poll all rig meters and return a flat dict (empty without a rig)."""
    m: dict[str, float] = {}
    if rig is None:
        return m
    strength = optional_read(rig.get_strength)
    if strength is not None:
        m["STRENGTH"] = strength
    m.update(rig.get_meters(levels=["ALC", "SWR", "RFPOWER_METER", "COMP_METER"]))
    rfpower = optional_read(rig.get_level, "RFPOWER")
    if rfpower is not None:
        m["RFPOWER"] = rfpower
    return m


# ---------------------------------------------------------------------------
# Console output (non-TUI mode)
# ---------------------------------------------------------------------------


def _print_cycle(
    now_str: str,
    pos: Position | None,
    grid: str,
    extras: dict,
) -> None:
    """Print one poll cycle to stdout (non-TUI mode only)."""
    if pos is None:
        print(f"[{now_str}] No GPS fix available\n")
        return
    gps_src = extras.get("gps_src", "?")
    print(f"[{now_str}] {pos.lat:.6f}, {pos.lon:.6f}  Grid: {grid}  (GPS: {gps_src})")
    location = extras.get("location")
    if location:
        cq = location.get("cq", "?")
        iaru = location.get("iaru", "?")
        print(f"  Zones: CQ {cq}  ITU {iaru}")
    freq = extras.get("freq")
    mode = extras.get("mode")
    if freq or mode:
        freq_mhz = f"{float(freq) / 1e6:.6f} MHz" if freq else "?"
        print(f"  Rig: {freq_mhz}  {mode or '?'}")
    meter_vals = extras.get("meters")
    if meter_vals:
        parts = []
        for name, val in meter_vals.items():
            if name == "STRENGTH":
                parts.append(f"S-meter: {val:+.0f}dB")
            elif name == "SWR":
                parts.append(f"SWR: {val:.1f}")
            else:
                label = name.replace("_METER", "").replace("_", " ")
                parts.append(f"{label}: {val:.2f}")
        print(f"  Meters: {', '.join(parts)}")
    print()


# ---------------------------------------------------------------------------
# Key listener (console mode)
# ---------------------------------------------------------------------------


def _dispatch_key(ch: str, stop: threading.Event, tui_sink) -> bool:
    """Handle one keypress. Returns True if the stop event was set."""
    if tui_sink is not None and tui_sink.command_mode:
        if ch in ("\r", "\n"):
            cmd = tui_sink.command_buf
            tui_sink.command_buf = ""
            tui_sink.command_mode = False
            if cmd.strip() in ("q", "quit"):
                stop.set()
                return True
            tui_sink.execute_command(cmd)
        elif ch == "\x1b":
            tui_sink.command_buf = ""
            tui_sink.command_mode = False
        elif ch in ("\x7f", "\x08"):  # Backspace (both Unix and Windows)
            tui_sink.command_buf = tui_sink.command_buf[:-1]
        elif ch == "\t":
            tui_sink.tab_complete()
        elif ch == "\x03":  # Ctrl+C
            tui_sink.command_buf = ""
            tui_sink.command_mode = False
        else:
            tui_sink.command_buf += ch
        tui_sink.refresh_command_bar()
        return False

    # Normal mode
    if ch == ":" and tui_sink is not None:
        tui_sink.command_mode = True
        tui_sink.command_buf = ""
        tui_sink.refresh_command_bar()
        return False
    if ch == "\x03":  # Ctrl+C
        stop.set()
        return True
    return False


def _key_listener(stop: threading.Event, tui_sink=None) -> None:
    """Background thread: ':q' to quit, route commands to TUI sink."""
    if sys.platform == "win32":
        import msvcrt

        while not stop.is_set():
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if _dispatch_key(ch, stop, tui_sink):
                    return
            else:
                time.sleep(0.1)
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while not stop.is_set():
                ch = sys.stdin.read(1)
                if _dispatch_key(ch, stop, tui_sink):
                    return
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _report_watchdog(wd_extras: dict, has_tui: bool) -> None:
    """Console notice for a watchdog outcome (the TUI raises its own alert)."""
    event = wd_extras.get("wd_event")
    if has_tui or event is None:
        return
    if event == "released":
        print("!! TX WATCHDOG: PTT forced OFF (radio confirmed in RX)")
    elif event == "rekeying":
        print(
            "!! TX WATCHDOG: radio keeps re-keying after PTT release — "
            "check the radio or other software!"
        )
    else:
        print("!! TX WATCHDOG: PTT release NOT confirmed — radio may still be transmitting!")


# ---------------------------------------------------------------------------
# Main polling loop
# ---------------------------------------------------------------------------


def run(
    rig: RigctldSource | None,
    sinks: list[PositionSink],
    interval: float = 2.0,
    once: bool = False,
    meters: bool = False,
    gps_fallback: GpsSource | None = None,
    watchdog: WatchdogConfig | None = None,
    static_pos: Position | None = None,
    position_note: Callable[[], tuple[object, str]] | None = None,
    on_rig_fix: Callable[[Position | None], None] | None = None,
) -> None:
    """Main polling loop.

    GPS is read from *rig* first.  If no fix, *gps_fallback* is tried.
    If neither has a fix, *static_pos* (from config) is used as last resort.
    Frequency, mode, and meters always come from *rig*.  *rig* is None for a radio
    without CAT control: only position sinks run, and there is no PTT to watch.
    *position_note* (console mode) returns (change key, one-line own-position source from
    aprsd); the line is printed when the key changes, not on every poll, and it never carries
    coordinates. *on_rig_fix* is told what the rig itself answered for its position each poll
    (None for no fix; never the fallback or the static position), for posting it to aprsd.
    """
    has_tui = any(_is_tui(s) for s in sinks)
    tui_sink = next((s for s in sinks if _is_tui(s)), None)

    stop = threading.Event()
    key_thread = threading.Thread(target=_key_listener, args=(stop, tui_sink), daemon=True)
    key_thread.start()

    wd = TxWatchdog(watchdog)

    if not has_tui:
        print(f"Rig:      {rig if rig is not None else 'none (no CAT control)'}")
        if gps_fallback:
            print(f"GPS fallback: {gps_fallback}")
        for sink in sinks:
            print(f"Sink:     {sink}")
        print(f"Poll interval: {interval}s  (Ctrl+C to stop)\n")

    last_key: object = None
    while True:
        try:
            if position_note is not None and not has_tui:
                key, note = position_note()
                if note and key != last_key:
                    print(f"  {note}")
                    last_key = key
            # Watchdog first and independent of GPS: it must see every poll.
            wd_extras: dict = {"ptt": None, "wd_tripped": False, "wd_release_failed": False}
            if rig is not None:
                try:
                    raw_ptt = rig.get_ptt()
                except OSError:
                    wd.update(None, rig, wd_extras)  # comms lost during TX?
                    _report_watchdog(wd_extras, has_tui)
                    raise
                wd_extras["ptt"] = raw_ptt
                wd.update(raw_ptt, rig, wd_extras)
                _report_watchdog(wd_extras, has_tui)

            pos, gps_src = resolve_position(rig, gps_fallback, static_pos)
            if on_rig_fix is not None:
                on_rig_fix(rig_own_fix(pos, gps_src))
            now_str = datetime.datetime.now().strftime("%H:%M:%S")

            if pos is not None:
                grid = maidenhead(pos.lat, pos.lon)
                mode, passband = (
                    optional_read(rig.get_mode_and_passband, default=(None, None))
                    if rig is not None
                    else (None, None)
                )
                extras: dict = {
                    "source_label": str(rig) if rig is not None else "no-rig",
                    "gps_src": gps_src,
                    "freq": optional_read(rig.get_frequency) if rig is not None else None,
                    "mode": mode,
                    "passband": passband,
                    "ptt": wd_extras["ptt"],
                    "wd_tripped": wd_extras["wd_tripped"],
                    "wd_release_failed": wd_extras["wd_release_failed"],
                    "location": _zone_lookup(pos.lat, pos.lon),
                }

                if meters:
                    extras["meters"] = collect_meters(rig)

                if not has_tui:
                    _print_cycle(now_str, pos, grid, extras)

                for sink in sinks:
                    msg = sink.send(pos, grid, **extras)
                    if msg and not has_tui:
                        print(f"  {msg}")
            else:
                if not has_tui:
                    _print_cycle(now_str, None, "", {})

            if not has_tui and pos is not None:
                print()

            if once:
                break

            for _ in range(int(interval * 10)):
                if stop.is_set():
                    break
                time.sleep(0.1)
            if stop.is_set():
                break

        except KeyboardInterrupt:
            break
        except (ConnectionError, OSError) as e:
            logger.warning("Connection error: {}", e)
            if has_tui:
                for s in sinks:
                    if _is_tui(s):
                        s.show_alert(
                            str(e), f"rigctld @ {rig.host}:{rig.port}" if rig else "position source"
                        )
            else:
                print(f"Connection error: {e} — retrying…")
            for _ in range(50):  # ~5 seconds
                if stop.is_set():
                    break
                time.sleep(0.1)
            if stop.is_set():
                break
            try:
                if rig is not None:
                    rig.reconnect()
                    logger.info("Reconnected to rigctld")
            except (ConnectionError, OSError) as re_err:
                logger.warning("Reconnect failed: {}", re_err)
