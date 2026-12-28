"""Compare the radio's clock with this computer's, and set it.

For radios that lose the time when they are off (a worn-out backup battery).  Icom radios
take hours and minutes but no seconds, so the time is sent just as a minute starts.
"""

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from loguru import logger

from rigtop.sources.rigctld import ClockUnsupportedError

# A clock that differs by a minute may only have been read around the turn of the minute.
_CONFIRM_AFTER = 10.0
# The startup check waits for a radio that is switched on later.
_RETRY_AFTER = 15.0
# Setting later than this into the minute would make the radio slow by as much.
_LATE = 2.0
_SET_ATTEMPTS = 5
# A computer without a battery-backed clock starts in the past until it gets the network time.
_OLDEST_PLAUSIBLE_YEAR = 2026

Say = Callable[[str, str], None]  # (severity, text)


def local_now() -> datetime:
    """This computer's local time, with its UTC offset."""
    return datetime.now().astimezone()


def minutes_off(radio: datetime | None, pc: datetime) -> int | None:
    """Whole minutes the radio is ahead (+) or behind (-); None if its date makes no sense.

    Compares moments, so a radio kept on UTC is right if its UTC offset says so.
    """
    if radio is None:
        return None
    pc_minute = pc.replace(second=0, microsecond=0)
    return round((radio - pc_minute).total_seconds() / 60)


def describe(radio: datetime | None, pc: datetime) -> str:
    off = minutes_off(radio, pc)
    if radio is None or off is None:
        return f"Radio clock has no valid date. PC: {pc:%Y-%m-%d %H:%M %z}"
    if off == 0:
        verdict = "agrees with the PC"
    else:
        size = f"{abs(off)} min" if abs(off) < 120 else f"{timedelta(minutes=abs(off))}"
        verdict = f"{size} {'ahead of' if off > 0 else 'behind'} the PC ({pc:%Y-%m-%d %H:%M %z})"
    return f"Radio clock {radio:%Y-%m-%d %H:%M %z}: {verdict}"


class RigClock:
    """Clock commands for one rig.  They wait and block: call them from their own thread."""

    def __init__(
        self,
        rig,
        say: Say,
        *,
        alive: Callable[[], bool] = lambda: True,
        now: Callable[[], datetime] = local_now,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._rig = rig
        self._say = say
        self._alive = alive
        self._now = now
        self._sleep = sleep
        self._busy = threading.Lock()  # one set at a time

    def show(self) -> None:
        try:
            self._say("information", describe(self._rig.get_clock(), self._now()))
        except ClockUnsupportedError:
            self._say("warning", "This radio has no clock that Hamlib can read")
        except OSError as e:
            self._say("error", f"Radio clock not read: {e}")

    def check_at_startup(self) -> None:
        """Wait for the radio to answer, then set its clock if it is wrong."""
        while self._alive():
            try:
                radio = self._rig.get_clock()
                if minutes_off(radio, self._now()) == 0:
                    logger.info("Radio clock agrees with the PC")
                    return
                self._sleep(_CONFIRM_AFTER)
                radio, pc = self._rig.get_clock(), self._now()
            except ClockUnsupportedError:
                self._say("warning", "sync_clock: this radio has no clock that Hamlib can set")
                return
            except OSError as e:
                logger.debug("Radio clock not read yet: {}", e)
                self._sleep(_RETRY_AFTER)
                continue
            if minutes_off(radio, pc) != 0:
                self.set(describe(radio, pc))
            return

    def set(self, why: str = "") -> None:
        """Set the radio to the PC's local time at the start of the next minute, and verify."""
        if not self._busy.acquire(blocking=False):
            self._say("information", "The radio clock is already being set")
            return
        try:
            self._set(why)
        finally:
            self._busy.release()

    def _set(self, why: str) -> None:
        if self._now().year < _OLDEST_PLAUSIBLE_YEAR:
            self._say("error", "Radio clock not set: this computer's own clock is wrong")
            return
        self._say("information", f"{why}. Setting it at the next full minute".removeprefix(". "))
        trouble = ""
        for _ in range(_SET_ATTEMPTS):
            target = self._wait_for_minute()
            if target is None:
                return
            try:
                if self._rig.get_ptt() is not False:
                    trouble = "the radio is transmitting, or its PTT state is unknown"
                    continue
                if (self._now() - target).total_seconds() > _LATE:
                    trouble = "the radio answers too slowly"
                    continue
                accepted = self._rig.set_clock(target)
                radio, pc = self._rig.get_clock(), self._now()
            except ClockUnsupportedError:
                self._say("warning", "This radio has no clock that Hamlib can set")
                return
            except OSError as e:
                trouble = str(e)
                continue
            # Hamlib only reports whether the date was taken, so the read-back decides.
            if radio is not None and minutes_off(radio, pc) == 0:
                self._say("information", f"Radio clock set to {radio:%Y-%m-%d %H:%M %z}")
                return
            trouble = "the radio did not take the new time" if accepted else "the radio refused"
        self._say("error", f"Radio clock NOT set: {trouble}")

    def _wait_for_minute(self) -> datetime | None:
        """Sleep until a minute starts and return it; None if the app ends meanwhile."""
        target = self._now().replace(second=0, microsecond=0) + timedelta(minutes=1)
        while (left := (target - self._now()).total_seconds()) > 0:
            if not self._alive():
                return None
            self._sleep(min(left, 1.0))
        return target
