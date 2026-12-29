"""Follow one satellite pass with the rig: tune at AOS, correct Doppler, restore at LOS.

Receive only: nothing here keys the radio, and the frequency is only touched while the rig
reports that it is *not* transmitting.
"""

from collections import deque
from collections.abc import Callable
from datetime import datetime
from enum import Enum

from loguru import logger

from rigtop.config import SatChannelConfig
from rigtop.satellites import Tracked, doppler_shift
from rigtop.sources import Position

# How far the wanted frequency may drift before the rig is retuned.  Retuning can briefly
# mute the receiver, and FM does not notice a few hundred Hz.
_RETUNE_HZ_FM = 500
_RETUNE_HZ_NARROW = 20
_STEP_HZ = 10
# The rig is this far from where it was put: somebody turned the knob.
MANUAL_TUNE_HZ = 500
# Failed attempts (one per tick) to restore the rig after a pass before giving up.
RESTORE_ATTEMPTS = 30


class TrackState(Enum):
    IDLE = "idle"
    ARMED = "armed"  # waiting for the satellite to rise
    TRACKING = "tracking"


class SatTracker:
    """State machine for one pass.  Not thread safe: one thread owns it.

    *quiet* must make sure that nothing can transmit through the rig (it gets the channel
    and may raise to refuse), *unquiet* undoes it and gets True only if the rig is back on
    its old frequency.  Messages for the operator are collected in ``events``.
    """

    def __init__(
        self,
        rig,
        orbit_for: Callable[[int], Tracked | None],
        position: Callable[[], Position | None],
        *,
        quiet: Callable[[SatChannelConfig], None] = lambda _ch: None,
        unquiet: Callable[[bool], None] = lambda _restored: None,
    ) -> None:
        self._rig = rig
        self._orbit_for = orbit_for
        self._position = position
        self._quiet = quiet
        self._unquiet = unquiet
        self.state = TrackState.IDLE
        self.channel: SatChannelConfig | None = None
        self.note = ""  # why tuning is on hold, "" when it is not
        self.events: deque[tuple[str, str]] = deque(maxlen=20)  # (severity, text)
        self._saved_freq: int | None = None
        self._saved_mode: str | None = None
        self._tuned: int | None = None  # what the rig was last told
        self._moved = False  # the rig has been sent to the satellite, so it must be restored
        self._restore_failures = 0
        self._ending = ""  # why tracking is being ended, "" while it goes on

    def _say(self, text: str, severity: str = "information") -> None:
        self.events.append((severity, text))

    def _to_idle(self) -> None:
        self.state = TrackState.IDLE
        self.channel = None
        self.note = ""
        self._tuned = None
        self._moved = False
        self._saved_freq = self._saved_mode = None
        self._restore_failures = 0
        self._ending = ""

    # ── Operator commands ────────────────────────────────────────────────────

    def arm(self, channel: SatChannelConfig) -> None:
        """Track the current or next pass on *channel*."""
        if self.state is TrackState.TRACKING:
            assert self.channel is not None
            if channel.norad != self.channel.norad:
                self._say(f"Still tracking {self.channel.sat}: :sat off first", "warning")
                return
            if self._rig_is_receiving():
                try:
                    self._quiet(channel)
                except Exception as e:
                    logger.exception("Cannot silence the modem for satellite reception")
                    self._say(f"Channel not changed: {e}", "error")
                    return
                self.channel = channel
                self._tuned = None  # forces a retune, with the new mode, on the next tick
                self._say(f"{channel.sat} {channel.name}: {channel.freq:.3f} MHz")
            else:
                self._say("Rig is transmitting: channel not changed", "warning")
            return
        self.channel = channel
        self.state = TrackState.ARMED
        self._say(f"{channel.sat} {channel.name} armed: the rig is tuned when it rises")

    def stop(self) -> None:
        """Stop tracking and put the rig back."""
        if self.state is TrackState.ARMED:
            self._say("Satellite tracking off")
            self._to_idle()
        elif self.state is TrackState.TRACKING:
            self._ending = "Satellite tracking off"
            try:
                self._finish()
            except OSError as e:
                self._give_up_restore(str(e))
            else:
                if self.state is TrackState.TRACKING:
                    self._say("The rig is restored as soon as it is receiving", "warning")

    # ── Once a second ────────────────────────────────────────────────────────

    def tick(self, now: datetime) -> None:
        """Advance; raises OSError when the rig does not answer (just call again)."""
        if self.state is TrackState.IDLE:
            return
        assert self.channel is not None
        if self._ending:
            self._retry_finish()
            return
        observer = self._position()
        orbit = self._orbit_for(self.channel.norad)
        if observer is None or orbit is None:
            self.note = "waiting for a position" if observer is None else "waiting for orbit data"
            return
        look = orbit.look(observer, now)
        if self.state is TrackState.ARMED:
            self.note = ""
            if look.el > 0:
                self._begin(look.range_rate)
        elif look.el <= 0:
            self._ending = f"{self.channel.sat} has set"
            self._retry_finish()
        else:
            self._follow(look.range_rate)

    def _retry_finish(self) -> None:
        """One attempt to restore the rig; gives up if it keeps failing (not while it is TX)."""
        try:
            ptt = self._finish()
        except OSError as e:
            self._restore_failures += 1
            if self._restore_failures >= RESTORE_ATTEMPTS:
                self._give_up_restore(str(e))
            raise
        if self.state is TrackState.TRACKING and ptt is None:
            self._restore_failures += 1
            if self._restore_failures >= RESTORE_ATTEMPTS:
                self._give_up_restore("PTT state unknown")

    def _read_ptt(self) -> bool | None:
        ptt = self._rig.get_ptt()
        self.note = {False: "", True: "transmitting: tuning on hold"}.get(
            ptt, "PTT unknown: tuning on hold"
        )
        return ptt

    def _rig_is_receiving(self) -> bool:
        return self._read_ptt() is False

    def _release_modem(self, restored: bool) -> None:
        try:
            self._unquiet(restored)
        except Exception as e:
            logger.exception("Cannot restore the modem after satellite reception")
            self._say(f"The modem was not restored: {e}", "error")

    def _wanted(self, range_rate: float) -> int:
        assert self.channel is not None
        hz = self.channel.freq * 1e6
        return round((hz + doppler_shift(hz, range_rate)) / _STEP_HZ) * _STEP_HZ

    def _rig_freq(self) -> int | None:
        try:
            return int(float(self._rig.get_frequency() or 0)) or None
        except ValueError:
            return None

    def _begin(self, range_rate: float) -> None:
        assert self.channel is not None
        ch = self.channel
        if not self._rig_is_receiving():
            return
        freq, mode = self._rig_freq(), self._rig.get_mode()
        if freq is None:
            self.note = "rig frequency unknown: waiting, it could not be restored"
            return
        try:
            self._quiet(ch)
        except Exception as e:
            logger.exception("Cannot silence the modem for satellite reception")
            self._say(f"Not tuning to {ch.sat}: {e}", "error")
            self._release_modem(True)  # the rig never moved
            self._to_idle()
            return
        self._saved_freq, self._saved_mode = freq, mode
        self.state = TrackState.TRACKING
        # Not tuned directly: silencing the modem takes seconds, so PTT is read again first.
        self._follow(range_rate)

    def _follow(self, range_rate: float) -> None:
        assert self.channel is not None
        if not self._rig_is_receiving():
            return
        if self._tuned is not None:
            actual = self._rig_freq()
            if actual is not None and abs(actual - self._tuned) > MANUAL_TUNE_HZ:
                self._say("Rig was tuned by hand: satellite tracking off", "warning")
                self._release_modem(False)
                self._to_idle()
                return
        hz = self._wanted(range_rate)
        limit = _RETUNE_HZ_FM if "FM" in self.channel.mode.upper() else _RETUNE_HZ_NARROW
        if self._tuned is None:
            self._tune_channel(hz)
        elif abs(hz - self._tuned) >= limit:
            if self._rig.set_freq(hz):
                self._tuned = hz
            else:
                self.note = f"rig refused {hz / 1e6:.4f} MHz"

    def _tune_channel(self, hz: int) -> None:
        """First tune to the channel: frequency and mode."""
        assert self.channel is not None
        ch = self.channel
        first, self._moved = not self._moved, True  # before the I/O: a lost reply may have tuned
        if not self._rig.set_freq(hz):
            if first:
                self._say(f"Rig did not accept {ch.freq:.3f} MHz: not tracking", "error")
                self._release_modem(True)  # the rig never moved
                self._to_idle()
            else:
                self.note = f"rig refused {hz / 1e6:.4f} MHz"
            return
        if not self._rig.set_mode(ch.mode):
            self._say(f"Rig did not accept mode {ch.mode}", "warning")
        self._tuned = hz  # last: if the mode command is lost, the next tick redoes both
        self._say(f"Tracking {ch.sat} {ch.name} on {ch.freq:.3f} MHz {ch.mode}")

    def _finish(self) -> bool | None:
        """Restore the rig, then let the modem loose.  Returns the PTT state it acted on.

        Does nothing unless the rig is receiving; OSError also leaves the state as it was.
        """
        ptt = self._read_ptt()
        if ptt is not False:
            return ptt
        assert self._saved_freq is not None  # _begin does not start without it
        why = self._ending
        restored = True
        if not self._moved:
            self._say(why)
        elif self._rig.set_freq(self._saved_freq):
            if self._saved_mode:
                self._rig.set_mode(self._saved_mode)
            self._say(f"{why}: back to {self._saved_freq / 1e6:.6f} MHz")
        else:
            restored = False
            self._say(f"{why}. The rig did NOT accept its old frequency back", "error")
        self._release_modem(restored)
        self._to_idle()
        return ptt

    def _give_up_restore(self, error: str) -> None:
        self._say(f"Satellite tracking off, rig NOT restored: {error}", "error")
        self._release_modem(False)
        self._to_idle()
