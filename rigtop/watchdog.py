"""TX watchdog: forces PTT off after a sustained transmission and verifies the release.

Shared by the console loop (``rigtop.app``) and the TUI poll worker.  The watchdog is
driven only by *raw* PTT observations (never by display-hold state) and a monotonic clock.

Semantics
---------
* A TX that lasts ``tx_timeout`` seconds triggers a forced release: ``set_ptt(False)``.
* Hamlib caches PTT for ~1000 ms and ``rig_set_ptt`` writes the *commanded* value into that
  cache, so a read-back straight after the command could echo the command instead of asking
  the radio.  The watchdog therefore waits ``verify_delay`` (1.2 s) before reading PTT back,
  and only counts the release as done when the read-back is RX.
* A failed release sets ``release_failed`` and is retried on every later update while the TX
  persists.  The radio's own TX time-out remains the independent last safeguard.
* A verified release ends that TX.  If the radio keys up again, that is a *new* TX with a
  full time-out window; but if this happens repeatedly (``REKEY_ALERT_AT`` consecutive
  re-keys without a single RX observation in between) the watchdog escalates with a
  ``"rekeying"`` event, because something else is keying the radio.
* ``UNKNOWN`` (no usable reading, e.g. comms lost) never starts a TX, keeps the clock of a
  TX already in progress running, and never triggers a release right after a verified one.

This module must not import ``rigtop.app`` or ``rigtop.sinks``.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from loguru import logger

from rigtop.config import WatchdogConfig
from rigtop.sources.rigctld import RigctldSource

REKEY_ALERT_AT = 2
"""Consecutive re-keys after a verified release at which ``"rekeying"`` is raised."""


class TxWatchdog:
    """Forces PTT off after a sustained TX and verifies that the release took effect.

    States: ``RX`` (PTT read back as off), ``TX`` (read back as on) and ``UNKNOWN``
    (no usable reading).  An UNKNOWN reading while a TX was in progress does not reset the
    timer — the radio is assumed to still be transmitting.

    After the time-out the watchdog calls ``set_ptt(False)``, waits *verify_delay* seconds
    (Hamlib's PTT cache would otherwise echo the command) and reads PTT back.  Only a
    read-back of RX counts as released (``tripped``); that also ends the TX, so a later
    key-up starts a fresh time-out window.  A failed release sets ``release_failed`` and is
    retried on every update.  If the radio keys up again after releases
    ``REKEY_ALERT_AT`` times in a row (no RX observed in between) ``rekeying`` is set and a
    ``"rekeying"`` event is emitted once for that episode.

    ``update()`` mutates *extras* when given: ``wd_tripped``, ``wd_release_failed``,
    ``wd_rekeying``, ``wd_event`` (``"released"``/``"release_failed"``/``"rekeying"`` on the
    update where that outcome is first reported, else ``None``) and, on a verified release,
    ``ptt = False``.
    """

    RX = "RX"
    TX = "TX"
    UNKNOWN = "UNKNOWN"

    def __init__(
        self,
        cfg: WatchdogConfig | None,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        verify_delay: float = 1.2,
    ):
        self._cfg = cfg
        self._clock = clock or (lambda: time.monotonic())
        self._sleep = sleep or (lambda s: time.sleep(s))
        self._verify_delay = verify_delay
        self._tx_start: float | None = None
        self._tripped = False
        self._release_failed = False
        self._failure_reported = False
        self._rekeys = 0
        self._rekeying = False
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
    def rekeying(self) -> bool:
        """True while the radio keeps keying up again right after verified releases."""
        return self._rekeying

    @property
    def state(self) -> str:
        return self._state

    def _try_release(self, rig: RigctldSource | None) -> bool:
        """Request RX, wait out Hamlib's PTT cache and confirm by reading PTT back.

        Never raises on I/O errors; returns True only if PTT reads back as RX.
        """
        if rig is None:
            return False
        try:
            rig.set_ptt(False)
        except OSError as e:
            logger.error("PTT release request failed: {}", e)
        # Hamlib caches PTT for 1000 ms and stores the commanded value on set, so an
        # immediate read-back could report our own command rather than the radio's state.
        self._sleep(self._verify_delay)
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
    ) -> None:
        """Feed one raw PTT observation (True=TX, False=RX, None=unknown)."""
        now = self._clock()
        event: str | None = None

        if ptt is False:
            if self._state == self.TX and self._tx_start is not None:
                logger.info("TX ended after {:.1f}s", now - self._tx_start)
            if self._tripped or self._release_failed or self._rekeying:
                logger.info("TX watchdog reset — radio back to RX")
            self._state = self.RX
            self._tx_start = None
            self._tripped = False
            self._release_failed = False
            self._failure_reported = False
            self._rekeys = 0
            self._rekeying = False
        elif ptt is True:
            if self._tripped:
                # TX seen after a verified release with no RX observation in between:
                # the radio keyed up again.  Treat it as a new TX with a full window.
                self._rekeys += 1
                self._tripped = False
                self._tx_start = now
                logger.warning("Radio keyed up again after PTT release (re-key #{})", self._rekeys)
                if self._rekeys >= REKEY_ALERT_AT and not self._rekeying:
                    self._rekeying = True
                    event = "rekeying"
                    logger.critical(
                        "TX WATCHDOG: radio keeps re-keying after PTT release "
                        "({} times in a row) — check the radio or other software",
                        self._rekeys,
                    )
            elif self._state != self.TX and self._tx_start is None:
                logger.info("TX started")
            self._state = self.TX
            if self._tx_start is None:
                self._tx_start = now
        else:
            if self._state == self.TX or self._tx_start is not None:
                logger.warning("PTT state unknown during TX — assuming still transmitting")
            self._state = self.UNKNOWN

        # Only guard a TX we have actually seen: UNKNOWN keeps a running clock going but can
        # never start one, and after a verified release no TX is in progress (_tx_start None).
        if self._cfg is not None and self._tx_start is not None:
            tx_dur = now - self._tx_start
            if tx_dur >= self._cfg.tx_timeout:
                event = self._trip(rig, tx_dur, extras)

        if extras is not None:
            extras["wd_tripped"] = self._tripped
            extras["wd_release_failed"] = self._release_failed
            extras["wd_rekeying"] = self._rekeying
            extras["wd_event"] = event

    def _trip(self, rig, tx_dur: float, extras: dict | None) -> str | None:
        assert self._cfg is not None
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
            # The verified RX ends this TX; a later key-up is a new TX with a full window.
            self._tx_start = None
            if extras is not None:
                extras["ptt"] = False
            logger.critical("TX WATCHDOG: PTT release verified — radio is in RX")
            return "released"
        self._release_failed = True
        logger.critical("PTT release NOT confirmed — radio may still be transmitting")
        if self._failure_reported:
            return None
        self._failure_reported = True
        return "release_failed"
