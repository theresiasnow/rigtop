"""Background work for satellites: orbit downloads, pass list, tracking and the modem.

One thread owns the tracker and the pass list and takes the operator's commands from a
queue, so the UI never waits for the rig.  A second one downloads orbits, so that a slow
network never delays the Doppler correction.
"""

import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from loguru import logger

from rigtop.config import SatChannelConfig, SatellitesConfig
from rigtop.sat_tracker import SatTracker, TrackState
from rigtop.satellites import (
    ElementStore,
    Look,
    Orbit,
    Pass,
    doppler_shift,
    find_channel,
    find_passes,
    merge_channels,
)
from rigtop.sources import Position

_PASS_LIST_AGE = 600  # seconds before the pass list is worked out again
_MOVED_DEG = 0.1  # ... or as soon as the station has moved this far
_PACKET_PROFILE = "aprs"  # Direwolf profile that decodes 1200 baud packet


@dataclass(frozen=True)
class SatRow:
    sat: str
    look: Look | None
    next_pass: Pass | None  # the current one while the satellite is up


@dataclass(frozen=True)
class SatView:
    """What the panel shows."""

    now: datetime
    rows: list[SatRow] = field(default_factory=list)
    state: TrackState = TrackState.IDLE
    channel: SatChannelConfig | None = None
    shift_hz: float | None = None  # Doppler on the tracked channel
    note: str = ""  # tracking on hold, and why
    problem: str = ""  # no position, old or missing orbits


@dataclass
class _Passes:
    orbit: Orbit
    observer: Position
    made: datetime
    passes: list[Pass]

    def usable(self, orbit: Orbit, observer: Position, now: datetime) -> bool:
        return (
            self.orbit is orbit
            and 0 <= (now - self.made).total_seconds() < _PASS_LIST_AGE
            and abs(self.observer.lat - observer.lat) < _MOVED_DEG
            and abs(self.observer.lon - observer.lon) < _MOVED_DEG
        )


class SatService:
    def __init__(
        self,
        config: SatellitesConfig,
        rig,
        *,
        launcher=None,
        beacon_enabled: Callable[[], bool] = lambda: True,
        foreign_modem: Callable[[], bool] = lambda: False,  # one that rigtop cannot silence
        on_view: Callable[[SatView], None],
        on_event: Callable[[str, str], None],  # (severity, text)
        alive: Callable[[], bool],
        store: ElementStore | None = None,
    ) -> None:
        self.channels = merge_channels(config.channel)
        self.position: Position | None = None  # set by the poll loop
        self.visible = False
        # Held while Direwolf is switched; the TUI takes it for its own switches too.
        self.modem_lock = threading.Lock()
        self._min_elevation = config.min_elevation
        self._launcher = launcher
        self._modem_name = getattr(launcher, "label", "Direwolf")
        self._beacon_enabled = beacon_enabled
        self._foreign_modem = foreign_modem
        self._on_view = on_view
        self._on_event = on_event
        self._alive = alive
        self._store = store
        self._commands: queue.Queue[SatChannelConfig | None] = queue.Queue()
        self._passes: dict[int, _Passes] = {}
        self._modem: tuple[bool, str | None] | None = None  # (running, profile) before tracking
        self._started = False
        self._tracker = SatTracker(
            rig,
            self._orbit,
            lambda: self.position,
            quiet=self._quiet_modem,
            unquiet=self._release_modem,
        )

    # ── UI side ──────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the threads (once).  Nothing is downloaded before this."""
        if self._started:
            return
        self._started = True
        # Daemon threads for the same reason as the propagation fetch: never delay the exit.
        threading.Thread(target=self._run, name="satellites", daemon=True).start()
        threading.Thread(target=self._fetch_loop, name="sat-orbits", daemon=True).start()

    def track(self, channel: SatChannelConfig) -> None:
        self._commands.put(channel)

    def stop_tracking(self) -> None:
        self._commands.put(None)

    @property
    def state(self) -> TrackState:
        return self._tracker.state

    @property
    def holds_modem(self) -> bool:
        """The rig is on a satellite (or about to be): nothing else may start a modem."""
        return self._modem is not None

    def find(self, sat: str, name: str = "") -> SatChannelConfig | None:
        return find_channel(self.channels, sat, name)

    # ── Modem ────────────────────────────────────────────────────────────────

    def _quiet_modem(self, ch: SatChannelConfig) -> None:
        """Make the modem unable to key the rig, and run it if *ch* carries packet."""
        lnchr = self._launcher
        with self.modem_lock:
            if self._foreign_modem():
                raise RuntimeError(
                    "a modem started outside rigtop is running and could transmit: stop it first"
                )
            running = lnchr is not None and lnchr.running
            if self._modem is None:
                self._modem = (running, lnchr.active_config if running else None)
            if lnchr is None or not (running or ch.packet):
                return
            try:
                if getattr(lnchr, "needs_receive_config", False):
                    self._quiet_by_config(ch, lnchr, running)
                    return
                profile = self._receive_profile(ch, lnchr, running)
                if profile is None:
                    self._tracker.events.append(
                        ("warning", "No Direwolf aprs config: listening without decoding")
                    )
                    return
                lnchr.switch_config(profile, receive_only=True)
                if not lnchr.running:
                    lnchr.start()
            except (OSError, RuntimeError) as e:
                if lnchr.running:
                    raise
                # Not running means it cannot transmit either: go on without decoding.
                logger.warning("The modem did not start for satellite reception: {}", e)
                self._tracker.events.append(("warning", f"{self._modem_name} did not start: {e}"))

    def _quiet_by_config(self, ch: SatChannelConfig, lnchr, running: bool) -> None:
        """For a modem that only its own receive_config can make receive only (Graywolf)."""
        if running:
            lnchr.stop()
        if not ch.packet:
            return
        if "receive" not in lnchr.source_configs:
            self._tracker.events.append(
                ("warning", f"No {self._modem_name} receive_config: listening without decoding")
            )
            return
        lnchr.switch_config("receive", receive_only=True)
        lnchr.start()

    @staticmethod
    def _receive_profile(ch: SatChannelConfig, lnchr, running: bool) -> str | None:
        if ch.packet:
            try:
                if lnchr.source_config(_PACKET_PROFILE).is_file():
                    return _PACKET_PROFILE
            except FileNotFoundError:
                pass
        return lnchr.active_config if running else None

    def _release_modem(self, restored: bool) -> None:
        """Put the modem back as it was; it stays quiet if the rig is not *restored*."""
        lnchr = self._launcher
        with self.modem_lock:
            before, self._modem = self._modem, None
            if lnchr is None or before is None:
                return
            was_running, profile = before
            if not was_running:
                if lnchr.running:
                    lnchr.stop()
                return
            if not restored:
                state = "receive only" if lnchr.running else "stopped"
                self._tracker.events.append(
                    (
                        "warning",
                        f"{self._modem_name} stays {state}; :dw {profile} restarts it normally",
                    )
                )
                return
            lnchr.switch_config(profile, beacon_enabled=self._beacon_enabled())
            if not lnchr.running:
                lnchr.start()

    # ── Threads ──────────────────────────────────────────────────────────────

    def _orbit(self, norad: int) -> Orbit | None:
        return self._store.get(norad) if self._store is not None else None

    def _fetch_loop(self) -> None:
        try:
            if self._store is None:
                self._store = ElementStore(c.norad for c in self.channels)
            while self._alive():
                time.sleep(self._store.refresh())
        except Exception as e:
            logger.exception("Satellite orbit updates stopped")
            if self._alive():
                self._on_event("error", f"Satellite orbit updates stopped: {e}")

    def _run(self) -> None:
        while self._alive():
            try:
                command = self._commands.get(timeout=1.0)
            except queue.Empty:
                self.step(datetime.now(UTC))
            else:
                self.step(datetime.now(UTC), command=command, has_command=True)

    def step(
        self,
        now: datetime,
        *,
        command: SatChannelConfig | None = None,
        has_command: bool = False,
    ) -> None:
        """One round: command, tracking, panel, messages.  Never raises."""
        try:
            if has_command:
                if command is None:
                    self._tracker.stop()
                else:
                    self._tracker.arm(command)
            self._tracker.tick(now)
        except OSError as e:
            logger.warning("Satellite tracking: rig did not answer: {}", e)
            self._tracker.note = "rig does not answer"
        except Exception:
            logger.exception("Satellite tracking failed")
            self._tracker.note = "tracking error, see the log"
        try:
            if self.visible:
                self._on_view(self.view(now))
            while self._tracker.events:
                self._on_event(*self._tracker.events.popleft())
        except Exception as e:
            if self._alive():
                logger.warning("Satellite panel update failed: {}", e)

    # ── Panel contents ───────────────────────────────────────────────────────

    def view(self, now: datetime) -> SatView:
        observer = self.position
        store_error = self._store.error if self._store is not None else ""
        if observer is None:
            return SatView(
                now, state=self.state, channel=self._tracker.channel, problem="No position yet"
            )
        rows: dict[int, SatRow] = {}
        oldest_days = 0.0
        for ch in self.channels:
            if ch.norad in rows:
                continue
            orbit = self._orbit(ch.norad)
            if orbit is None:
                rows[ch.norad] = SatRow(ch.sat, None, None)
                continue
            oldest_days = max(oldest_days, (now - orbit.epoch).total_seconds() / 86400)
            try:
                rows[ch.norad] = self._row(ch, orbit, observer, now)
            except ValueError as e:  # SGP4 cannot follow it, e.g. it has decayed
                logger.debug("{}: {}", ch.sat, e)
                rows[ch.norad] = SatRow(ch.sat, None, None)

        channel = self._tracker.channel
        shift = None
        if channel is not None and channel.norad in rows:
            look = rows[channel.norad].look
            if look is not None and look.el > 0:
                shift = doppler_shift(channel.freq * 1e6, look.range_rate)
        problem = store_error
        if oldest_days > 7:
            problem = f"Orbits up to {oldest_days:.0f} days old. {store_error}".strip()
        far = datetime.max.replace(tzinfo=UTC)
        return SatView(
            now,
            rows=sorted(
                rows.values(),
                key=lambda r: r.next_pass.aos if r.next_pass else far,
            ),
            state=self.state,
            channel=channel,
            shift_hz=shift,
            note=self._tracker.note,
            problem=problem,
        )

    def _row(self, ch: SatChannelConfig, orbit: Orbit, observer: Position, now: datetime) -> SatRow:
        known = self._passes.get(ch.norad)
        if known is None or not known.usable(orbit, observer, now):
            known = _Passes(
                orbit,
                observer,
                now,
                find_passes(orbit, observer, now, min_elevation=self._min_elevation),
            )
            self._passes[ch.norad] = known
        upcoming = next((p for p in known.passes if p.los > now), None)
        return SatRow(ch.sat, orbit.look(observer, now), upcoming)
