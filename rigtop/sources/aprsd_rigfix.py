"""Post the radio's own fix to aprsd (`POST /v1/position`), opt-in and off the poll loop.

RigTop owns the rigctld session, so it is the one place that can read the radio's own position
without a second hardware owner. aprsd accepts that fix for a configured source of
`type = "api"` (default name `ic705`). This module only forwards it:

- only a fix read from the rig itself (rigctld `get_position`) is ever offered: never RigTop's
  static position, the GPS2IP fallback or anything seen in APRS traffic. No fix, nothing posted,
  so aprsd's `max_age` lets the source go stale honestly;
- rigctld gives no GPS time, so `time` is the host's UTC clock at the moment the position was
  read from the rig (whole seconds, `...Z`);
- the poll loop only calls `offer()` (a lock and an assignment). A dedicated thread posts the
  latest reading through `request_json`, the one HTTP path to aprsd, with bounded timeouts and
  backoff; it makes no CAT connection and transmits nothing;
- Hamlib's `get_position` carries latitude, longitude and altitude only: no fix status, satellite
  count or GPS time. A radio that lost its lock, or is set to a manual position, keeps answering
  with its last-known/typed position, which looks like a fix. The one signal here is that such a
  position never changes, so a position identical for longer than HELD_FIX_MIN (or
  HELD_FIX_POSTS post intervals, if longer) is no longer posted and the view says so; aprsd's
  `max_age` then lets the source go stale honestly. A changed position resumes posting at once;
- coordinates are sensitive: they live only in the single-slot handoff and the request body.
  Nothing here logs them, and the view, status line and errors never carry them.
"""

from __future__ import annotations

import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from loguru import logger

from rigtop.config import POSITION_SOURCE_PATTERN
from rigtop.sources.aprsd import (
    MAX_BACKOFF,
    ApiIncompatibleError,
    AprsdRefused,
    AprsdUncertain,
    AprsdUnreachable,
    backoff_delay,
    fetch_info,
    request_json,
)
from rigtop.sources.aprsd_position import POSITION_CAP

if TYPE_CHECKING:
    from collections.abc import Callable

    from rigtop.sources import Position

MIN_POST_INTERVAL = 2.0  # seconds; a fix is never posted more often than that
ALT_MIN, ALT_MAX = -1000.0, 100000.0  # metres, as aprsd accepts them
POST_TIMEOUT = 3.0  # seconds a single request may take
MAX_FIX_AGE = 20.0  # seconds; a reading older than this is never posted (aprsd max_age is 30)
_IDLE_CHECK = 1.0  # seconds between looks at the slot while there is nothing to post
# A position bit-for-bit identical for longer than max(HELD_FIX_MIN, HELD_FIX_POSTS * interval)
# seconds is a held (no lock) or manual position, not a live fix, and is not posted. A receiver
# with a lock jitters by metres, so this does not trip on a stationary radio with a real fix.
HELD_FIX_MIN = 60.0
HELD_FIX_POSTS = 12
CLOCK_TOLERANCE = 2.0  # seconds a new reading may trail the last posted time (whole-second times)

WAITING, POSTING, REFUSED, UNAVAILABLE = "waiting", "posting", "refused", "unavailable"
HELD, CLOCK = "held", "clock"  # not posting: position not changing / host clock went back
WAITING_TEXT = "no rig fix to post to aprsd"
HELD_TEXT = "rig position not changing (no GPS lock?), not posting"
CLOCK_TEXT = "rig fix not posted: host clock went back"
NO_FIX_NOTE = "no rig fix: not posting to aprsd"  # console: a posting poster lost the fix
_TRANSIENT = (HELD, CLOCK)  # views that follow the readings, not the result of a post

_SOURCE_NAME = re.compile(POSITION_SOURCE_PATTERN)


def source_name_ok(name: object) -> bool:
    return isinstance(name, str) and _SOURCE_NAME.fullmatch(name) is not None


def _word(value: object, limit: int = 40) -> str:
    """A short [A-Za-z0-9_-] token from untrusted aprsd JSON (an error code), "" otherwise."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c.isascii() and (c.isalnum() or c in "_-"))[:limit]


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an int too large for a float
        return None
    return number if math.isfinite(number) else None


def clean_fix(pos: Position | None) -> tuple[float, float, float | None] | None:
    """(lat, lon, alt) when *pos* is a plausible rig fix, else None.

    Finite numbers, lat/lon in range and not 0,0 (a receiver default, not a fix). An altitude
    outside -1000..100000 m (or not a number) is left out: the horizontal fix is still good, and
    aprsd would otherwise refuse the whole post and drop the source's previous fix.
    """
    if pos is None:
        return None
    lat, lon = _number(pos.lat), _number(pos.lon)
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
        return None
    alt = _number(pos.alt)
    if alt is not None and not ALT_MIN <= alt <= ALT_MAX:
        alt = None
    return lat, lon, alt


def iso_utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def post_position(url: str, token: str, body: dict, timeout: float = POST_TIMEOUT) -> object:
    """POST /v1/position through the shared request path. Raises what `request_json` raises."""
    return request_json("POST", url, token, "/v1/position", body, timeout, lenient=True)


@dataclass(frozen=True)
class _Reading:
    lat: float
    lon: float
    alt: float | None
    mono: float  # monotonic time it was read: its age
    when: datetime  # UTC wall time it was read, whole seconds: the `time` that is posted
    since: float  # monotonic time this exact position was first read (it has not changed since)


@dataclass(frozen=True)
class FixPostView:
    """What the UI shows, one immutable snapshot (safe to read from any thread). No coordinates."""

    state: str = WAITING  # WAITING | POSTING | REFUSED | UNAVAILABLE | HELD | CLOCK
    text: str = WAITING_TEXT  # one line for the user


def console_note(view: FixPostView, was_active: bool = False) -> tuple[tuple, str]:
    """(change key, line) for console mode: printed when the key changes.

    Nothing is said while waiting for a first fix; waiting after the poster was active (posting,
    or stopped for another reason) says that posting stopped.
    """
    if view.state == WAITING:
        return (view.state, view.text), (NO_FIX_NOTE if was_active else "")
    return (view.state, view.text), view.text


class RigFixPoster:
    """Posts the latest fresh rig fix to aprsd on a steady cadence, from its own thread.

    `offer()` is the only call the poll loop makes. A failure never reaches the caller: it
    becomes a one-line `view()` and a backoff (up to MAX_BACKOFF), and is logged once per
    change, never per attempt.
    """

    def __init__(
        self,
        url: str,
        token: str,
        source: str,
        interval: float = 5.0,
        *,
        max_fix_age: float = MAX_FIX_AGE,
        post: Callable[..., object] = post_position,
        info: Callable[..., object] = fetch_info,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not source_name_ok(source):
            raise ValueError("aprsd position source name is not valid")
        self._url = url
        self._token = token
        self._source = source
        self._interval = max(interval, MIN_POST_INTERVAL)
        self._hold_bound = max(HELD_FIX_MIN, HELD_FIX_POSTS * self._interval)
        self._max_fix_age = max_fix_age
        self._post = post
        self._info = info
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._slot: _Reading | None = None  # the single-slot handoff: only the latest reading
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._view = FixPostView()
        self._caps: frozenset[str] | None = None  # None: GET /v1 must be (re-)read
        self._failures = 0
        self._last_attempt: float | None = None
        self._posted_when: datetime | None = None  # the `time` of the reading aprsd last accepted
        self._tried_when: datetime | None = None  # the `time` of the reading last sent
        self._refused_when: datetime | None = None  # ... and the last one aprsd refused with 422
        # offer(): the previous position and when it was first read. A gap of "no fix" does not
        # reset it: a radio that drops out now and then must not escape the held-position check.
        self._seen_fix: tuple | None = None
        self._seen_since = 0.0  # offer(): when that exact position was first read
        self._base = FixPostView()  # the last view that was not HELD/CLOCK: what to go back to
        self._retry_at = 0.0  # monotonic time before which nothing is attempted
        self._logged: tuple[str, str] | None = None

    # ---- the poll loop's side ------------------------------------------------------------

    def offer(self, pos: Position | None) -> None:
        """Hand over what the rig just answered (None: no fix). Cheap, never raises, never blocks.

        The caller must pass only a position read from the rig itself.
        """
        try:
            fix = clean_fix(pos)
            reading = None
            if fix is not None:
                when = self._wall().astimezone(UTC).replace(microsecond=0)
                now = self._clock()
                if fix != self._seen_fix:  # any change of lat, lon or alt: a live fix moves
                    self._seen_fix, self._seen_since = fix, now
                reading = _Reading(*fix, now, when, self._seen_since)
            with self._lock:
                self._slot = reading
        except Exception:  # a failing hand-off must never reach the poll loop
            logger.warning("rig fix hand-off to aprsd failed")

    def view(self) -> FixPostView:
        return self._view

    # ---- the worker's side ---------------------------------------------------------------

    def _fresh(self) -> _Reading | None:
        with self._lock:
            reading = self._slot
        if reading is None or self._clock() - reading.mono > self._max_fix_age:
            return None
        return reading

    def step(self) -> float:
        """One look at the slot and at most one post. Returns the seconds to wait. Never raises.

        Every outcome of talking to aprsd becomes a view and a delay; the retry never comes
        sooner than the cadence, and failures back off up to MAX_BACKOFF.
        """
        try:
            return self._step()
        except AprsdRefused as e:
            text, slow = self._refused_text(e)
            flat = e.status == 422  # the reading was refused, not aprsd: the next one may be fine
            if flat:
                self._refused_when = self._tried_when
            return self._failed(REFUSED, text, slow=slow, flat=flat)
        except AprsdUnreachable:
            return self._failed(UNAVAILABLE, "rig fix not posted: aprsd unreachable")
        except AprsdUncertain as e:
            what = "did not answer in time" if e.timed_out else "connection lost"
            return self._failed(UNAVAILABLE, f"rig fix not posted: aprsd {what}")
        except ApiIncompatibleError:
            return self._failed(REFUSED, "aprsd refused: unsupported API version", slow=True)
        except OSError, ValueError, TypeError, RecursionError:  # aprsd answered, unusably
            return self._failed(UNAVAILABLE, "rig fix not posted: aprsd gave an unusable answer")
        except Exception as e:  # a worker that dies silently is worse than a noisy one
            logger.warning("aprsd rig fix post failed unexpectedly ({})", type(e).__name__)
            return self._failed(UNAVAILABLE, "rig fix not posted: aprsd client error")

    def _step(self) -> float:
        if self._stop.is_set():
            return 0.0
        now = self._clock()
        reading = self._fresh()
        if reading is None:
            if self._view.state in (POSTING, WAITING, *_TRANSIENT):  # the fix is gone
                self._set(WAITING, WAITING_TEXT)
            return max(_IDLE_CHECK, self._retry_at - now)
        if reading.mono - reading.since > self._hold_bound:
            # Not changing for this long: a held or manual position, not a live fix.
            self._set(HELD, HELD_TEXT, transient=True)
            return _IDLE_CHECK
        floor = max(
            (w for w in (self._posted_when, self._refused_when) if w is not None), default=None
        )
        not_newer = floor is not None and reading.when <= floor
        if (
            not_newer
            and self._posted_when is not None
            and self._posted_when - reading.when > timedelta(seconds=CLOCK_TOLERANCE)
        ):
            self._set(CLOCK, CLOCK_TEXT, transient=True)  # never post a time older than aprsd's
            return _IDLE_CHECK
        if self._view.state in _TRANSIENT:  # the reason to hold back is gone
            self._set(self._base.state, self._base.text)
        if now < self._retry_at:
            return self._retry_at - now
        if self._last_attempt is not None and now - self._last_attempt < self._interval:
            return self._interval - (now - self._last_attempt)
        if not_newer:
            return _IDLE_CHECK  # nothing newer than what aprsd already holds or has refused
        self._last_attempt = now
        if self._caps is None:
            self._caps = self._info(self._url, self._token, needed=None).capabilities
        if POSITION_CAP not in self._caps:
            self._caps = None  # look again later: aprsd may be upgraded or reconfigured
            return self._failed(REFUSED, "aprsd has no position support (old aprsd?)", slow=True)
        body = {
            "lat": reading.lat,
            "lon": reading.lon,
            "time": iso_utc(reading.when),
            "source": self._source,
            "kind": "local",
        }
        if reading.alt is not None:
            body["alt"] = reading.alt
        self._tried_when = reading.when
        self._post(self._url, self._token, body)
        self._posted_when = reading.when
        self._failures = 0
        self._retry_at = 0.0
        self._set(POSTING, f"posting rig fix to aprsd as {self._source}")
        return self._interval

    def _refused_text(self, e: AprsdRefused) -> tuple[str, bool]:
        """(text, slow): why aprsd said no in one line, without anything from the reply body."""
        code = _word(e.code)
        if e.status in (401, 403):
            return "aprsd refused: token rejected (check [aprsd] token)", False
        if e.status == 409 and code == "source_not_accepting":
            return f"aprsd refused: no api-type position source named {self._source}", True
        if e.status == 422:
            return f"aprsd refused the rig fix ({code or 'invalid'})", False
        return f"aprsd refused: HTTP {e.status}", False

    def _failed(self, state: str, text: str, *, slow: bool = False, flat: bool = False) -> float:
        """Show a failure and return the delay. *flat*: aprsd answered, so retry on the normal
        cadence (a new reading each time) instead of backing off like for a transport failure."""
        if flat:
            self._failures = 0
            delay = self._interval
        else:
            self._failures += 1
            self._caps = None  # re-read GET /v1: the service may have been replaced
            delay = MAX_BACKOFF if slow else backoff_delay(self._interval, self._failures)
        self._retry_at = self._clock() + delay
        self._set(state, text)
        return delay

    def _set(self, state: str, text: str, *, transient: bool = False) -> None:
        self._view = FixPostView(state, text)
        if not transient:
            self._base = self._view
        if (state, text) != self._logged:  # one line per change, never per attempt
            self._logged = (state, text)
            level = "WARNING" if state in (REFUSED, UNAVAILABLE, *_TRANSIENT) else "INFO"
            logger.log(level, "aprsd rig fix: {}", text)

    # ---- thread -------------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="aprsd-rigfix", daemon=True)
        self._thread.start()

    def stop(self, wait: float = 0.0) -> None:
        """Stop posting. Safe to call twice, before start() and from any thread."""
        self._stop.set()
        thread = self._thread
        if wait > 0 and thread is not None and thread is not threading.current_thread():
            thread.join(wait)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.step())
