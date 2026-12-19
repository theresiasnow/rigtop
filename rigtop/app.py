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
from rigtop.sources import GpsSource, Position
from rigtop.sources.rigctld import RigctldSource
from rigtop.zones import lookup as _zone_lookup


def _is_tui(sink: PositionSink) -> bool:
    return getattr(sink, "tui", False)


# ---------------------------------------------------------------------------
# TX watchdog
# ---------------------------------------------------------------------------


class TxWatchdog:
    """Forces PTT off after a sustained TX and verifies that the release took effect.

    Shared by the console loop and the TUI poll worker.  It is driven only by *raw* PTT
    observations (never by display-hold state) and a monotonic clock.

    States: ``RX`` (PTT read back as off), ``TX`` (read back as on) and ``UNKNOWN``
    (no usable reading, e.g. comms lost).  An UNKNOWN reading while a TX was in
    progress does not reset the timer — the radio is assumed to still be transmitting.

    A release is only reported as done (``tripped``) when ``get_ptt()`` reads back RX
    afterwards.  Otherwise ``release_failed`` is set and the release is retried on
    every update; the rig's own TX time-out remains the independent last safeguard.

    ``update()`` mutates *extras* when given: ``wd_tripped``, ``wd_release_failed``,
    ``wd_event`` (``"released"``/``"release_failed"`` on the update where that outcome is
    first reported, else ``None``) and, on a verified release, ``ptt = False``.
    """

    RX = "RX"
    TX = "TX"
    UNKNOWN = "UNKNOWN"

    def __init__(self, cfg: WatchdogConfig | None, clock: Callable[[], float] | None = None):
        self._cfg = cfg
        self._clock = clock or (lambda: time.monotonic())
        self._tx_start: float | None = None
        self._tripped = False
        self._release_failed = False
        self._failure_reported = False
        self._state = self.UNKNOWN

    @property
    def tripped(self) -> bool:
        """True while a forced release has been verified (until PTT is seen off)."""
        return self._tripped

    @property
    def release_failed(self) -> bool:
        """True while the radio is past the TX limit and PTT release is unconfirmed."""
        return self._release_failed

    @property
    def state(self) -> str:
        return self._state

    def _try_release(self, rig: RigctldSource | None) -> bool:
        """Request RX and confirm by reading PTT back.  Never raises on I/O errors."""
        if rig is None:
            return False
        try:
            rig.set_ptt(False)
        except OSError as e:
            logger.error("PTT release request failed: {}", e)
        try:
            return rig.get_ptt() is False
        except OSError as e:
            logger.error("PTT release could not be verified: {}", e)
            return False

    def update(
        self,
        ptt: bool | None,
        rig: RigctldSource | None,
        extras: dict | None = None,
        tui_sink=None,
    ) -> None:
        """Feed one raw PTT observation (True=TX, False=RX, None=unknown)."""
        now = self._clock()
        event: str | None = None

        if ptt is False:
            if self._state == self.TX and self._tx_start is not None:
                logger.info("TX ended after {:.1f}s", now - self._tx_start)
            if self._tripped or self._release_failed:
                logger.info("TX watchdog reset — radio back to RX")
            self._state = self.RX
            self._tx_start = None
            self._tripped = False
            self._release_failed = False
            self._failure_reported = False
        elif ptt is True:
            if self._state != self.TX and self._tx_start is None:
                logger.info("TX started")
            self._state = self.TX
            if self._tx_start is None:
                self._tx_start = now
        else:
            if self._state == self.TX or self._tx_start is not None:
                logger.warning("PTT state unknown during TX — assuming still transmitting")
            self._state = self.UNKNOWN

        # Only guard a TX we have actually seen; UNKNOWN keeps that clock running.
        guard = ptt is True or (ptt is None and not self._tripped)
        if self._cfg is not None and self._tx_start is not None and guard:
            tx_dur = now - self._tx_start
            if tx_dur >= self._cfg.tx_timeout:
                event = self._trip(rig, tx_dur, extras, tui_sink)

        if extras is not None:
            extras["wd_tripped"] = self._tripped
            extras["wd_release_failed"] = self._release_failed
            extras["wd_event"] = event

    def _trip(self, rig, tx_dur: float, extras: dict | None, tui_sink) -> str | None:
        assert self._cfg is not None
        if self._release_failed or self._tripped:
            # Re-attempt: either the last release failed, or the rig is keyed again.
            self._tripped = False
        logger.critical(
            "TX WATCHDOG: transmitting for {:.0f}s (limit {}s) — forcing PTT off",
            tx_dur,
            self._cfg.tx_timeout,
        )
        if self._try_release(rig):
            self._tripped = True
            self._release_failed = False
            self._failure_reported = False
            self._state = self.RX
            # _tx_start is kept so a rig that re-keys is released again immediately.
            if extras is not None:
                extras["ptt"] = False
            logger.info("PTT release verified — radio is in RX")
            if tui_sink is not None:
                tui_sink.show_watchdog_alert(tx_dur, self._cfg.tx_timeout)
            return "released"
        self._release_failed = True
        logger.critical("PTT release NOT confirmed — radio may still be transmitting")
        if self._failure_reported:
            return None
        self._failure_reported = True
        if tui_sink is not None:
            tui_sink.show_watchdog_alert(tx_dur, self._cfg.tx_timeout)
        return "release_failed"


# ---------------------------------------------------------------------------
# GPS resolution
# ---------------------------------------------------------------------------


def resolve_position(
    rig: RigctldSource,
    gps_fallback: GpsSource | None,
    static_pos: Position | None,
) -> tuple[Position | None, str]:
    """Return the best available position and its source label."""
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


def collect_meters(rig: RigctldSource) -> dict[str, float]:
    """Poll all rig meters and return a flat dict."""
    m: dict[str, float] = {}
    strength = rig.get_strength()
    if strength is not None:
        m["STRENGTH"] = strength
    m.update(rig.get_meters(levels=["ALC", "SWR", "RFPOWER_METER", "COMP_METER"]))
    rfpower = rig.get_level("RFPOWER")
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
    else:
        print("!! TX WATCHDOG: PTT release NOT confirmed — radio may still be transmitting!")


# ---------------------------------------------------------------------------
# Main polling loop
# ---------------------------------------------------------------------------


def run(
    rig: RigctldSource,
    sinks: list[PositionSink],
    interval: float = 2.0,
    once: bool = False,
    meters: bool = False,
    gps_fallback: GpsSource | None = None,
    watchdog: WatchdogConfig | None = None,
    static_pos: Position | None = None,
) -> None:
    """Main polling loop.

    GPS is read from *rig* first.  If no fix, *gps_fallback* is tried.
    If neither has a fix, *static_pos* (from config) is used as last resort.
    Frequency, mode, and meters always come from *rig*.
    """
    has_tui = any(_is_tui(s) for s in sinks)
    tui_sink = next((s for s in sinks if _is_tui(s)), None)

    stop = threading.Event()
    key_thread = threading.Thread(target=_key_listener, args=(stop, tui_sink), daemon=True)
    key_thread.start()

    wd = TxWatchdog(watchdog)

    if not has_tui:
        print(f"Rig:      {rig}")
        if gps_fallback:
            print(f"GPS fallback: {gps_fallback}")
        for sink in sinks:
            print(f"Sink:     {sink}")
        print(f"Poll interval: {interval}s  (Ctrl+C to stop)\n")

    while True:
        try:
            # Watchdog first and independent of GPS: it must see every poll.
            wd_extras: dict = {}
            try:
                raw_ptt = rig.get_ptt()
            except OSError:
                wd.update(None, rig, wd_extras, tui_sink)  # comms lost during TX?
                _report_watchdog(wd_extras, has_tui)
                raise
            wd_extras["ptt"] = raw_ptt
            wd.update(raw_ptt, rig, wd_extras, tui_sink)
            _report_watchdog(wd_extras, has_tui)

            pos, gps_src = resolve_position(rig, gps_fallback, static_pos)
            now_str = datetime.datetime.now().strftime("%H:%M:%S")

            if pos is not None:
                grid = maidenhead(pos.lat, pos.lon)
                mode, passband = rig.get_mode_and_passband()
                extras: dict = {
                    "source_label": str(rig),
                    "gps_src": gps_src,
                    "freq": rig.get_frequency(),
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
                        s.show_alert(str(e), f"rigctld @ {rig.host}:{rig.port}")
            else:
                print(f"Connection error: {e} — retrying…")
            for _ in range(50):  # ~5 seconds
                if stop.is_set():
                    break
                time.sleep(0.1)
            if stop.is_set():
                break
            try:
                rig.reconnect()
                logger.info("Reconnected to rigctld")
            except (ConnectionError, OSError) as re_err:
                logger.warning("Reconnect failed: {}", re_err)
