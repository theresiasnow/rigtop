"""Satellite passes and Doppler: orbit data, look angles, pass prediction, downlink list.

No rig access and no UI here (see ``sat_tracker.py`` and ``sinks/sat_panel.py``).  Only
:class:`Orbit` needs the ``sgp4`` package, and imports it when an orbit is built.
"""

import csv
import http.client
import io
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from loguru import logger

from rigtop.config import SatChannelConfig
from rigtop.sources import Position

C_KM_S = 299_792.458
_EARTH_RADIUS_KM = 6378.137  # WGS84
_EARTH_FLATTENING = 1 / 298.257223563
_EARTH_ROTATION = 7.292115e-5  # rad/s

# Receive (downlink) channels, checked against ARISS and SatNOGS in December 2026.  The ISS
# changes its frequencies now and then: [[satellites.channel]] in rigtop.toml overrides an
# entry with the same satellite and channel name, or adds a new one.
DEFAULT_CHANNELS: tuple[SatChannelConfig, ...] = (
    SatChannelConfig(sat="ISS", norad=25544, name="aprs", freq=437.825, packet=True),
    SatChannelConfig(sat="ISS", norad=25544, name="voice", freq=437.800),
    SatChannelConfig(sat="ISS", norad=25544, name="sstv", freq=145.800),
    SatChannelConfig(sat="ISS", norad=25544, name="sstv-uhf", freq=437.550),
    SatChannelConfig(sat="SO-50", norad=27607, name="voice", freq=436.795),
    SatChannelConfig(sat="AO-91", norad=43017, name="voice", freq=145.960),
    SatChannelConfig(sat="PO-101", norad=43678, name="voice", freq=145.900),
    SatChannelConfig(sat="RS-44", norad=44909, name="beacon", freq=435.605, mode="CW"),
)


def merge_channels(user: Iterable[SatChannelConfig]) -> list[SatChannelConfig]:
    """The built-in channels with the user's laid over them (same sat + name replaces)."""
    merged = {(c.sat.upper(), c.name.lower()): c for c in DEFAULT_CHANNELS}
    for ch in user:
        merged[(ch.sat.upper(), ch.name.lower())] = ch
    return list(merged.values())


def find_channel(
    channels: Iterable[SatChannelConfig], sat: str, name: str = ""
) -> SatChannelConfig | None:
    """The channel *name* of *sat*, or the satellite's first one when no name is given."""
    for ch in channels:
        if ch.sat.upper() == sat.upper() and (not name or ch.name.lower() == name.lower()):
            return ch
    return None


def doppler_shift(freq_hz: float, range_rate: float) -> float:
    """Shift in Hz of a downlink at *freq_hz*; *range_rate* in km/s, negative = approaching."""
    return -freq_hz * range_rate / C_KM_S


# ── Geometry ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Look:
    """A satellite as seen from the ground."""

    az: float  # degrees, 0 = north, clockwise
    el: float  # degrees above the horizon
    range_km: float
    range_rate: float  # km/s, negative = approaching


class Tracked(Protocol):
    def look(self, observer: Position, when: datetime) -> Look: ...


def julian_date(when: datetime) -> tuple[float, float]:
    """*when* as (whole, fraction) Julian days."""
    t = when.astimezone(UTC)
    midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.toordinal() + 1721424.5, (t - midnight).total_seconds() / 86400


def gmst(jd: float, fr: float) -> float:
    """Greenwich mean sidereal time in radians (IAU 1982)."""
    t = (jd - 2451545.0 + fr) / 36525.0
    seconds = 67310.54841 + (876600.0 * 3600 + 8640184.812866) * t + 0.093104 * t**2 - 6.2e-6 * t**3
    return math.radians(seconds / 240.0) % math.tau


def _observer_ecef(pos: Position) -> tuple[float, float, float]:
    lat, lon = math.radians(pos.lat), math.radians(pos.lon)
    alt = (pos.alt or 0.0) / 1000
    e2 = _EARTH_FLATTENING * (2 - _EARTH_FLATTENING)
    n = _EARTH_RADIUS_KM / math.sqrt(1 - e2 * math.sin(lat) ** 2)
    return (
        (n + alt) * math.cos(lat) * math.cos(lon),
        (n + alt) * math.cos(lat) * math.sin(lon),
        (n * (1 - e2) + alt) * math.sin(lat),
    )


def look_from_teme(r, v, theta: float, observer: Position) -> Look:
    """Look angles from an inertial (TEME) position *r* km and velocity *v* km/s.

    *theta* is the sidereal angle.  Polar motion is ignored (metres).
    """
    c, s = math.cos(theta), math.sin(theta)
    x, y, z = c * r[0] + s * r[1], -s * r[0] + c * r[1], r[2]
    vx = c * v[0] + s * v[1] + _EARTH_ROTATION * y
    vy = -s * v[0] + c * v[1] - _EARTH_ROTATION * x
    ox, oy, oz = _observer_ecef(observer)
    dx, dy, dz = x - ox, y - oy, z - oz
    rng = math.sqrt(dx * dx + dy * dy + dz * dz)

    lat, lon = math.radians(observer.lat), math.radians(observer.lon)
    sin_lat, cos_lat, sin_lon, cos_lon = math.sin(lat), math.cos(lat), math.sin(lon), math.cos(lon)
    east = -sin_lon * dx + cos_lon * dy
    north = -sin_lat * cos_lon * dx - sin_lat * sin_lon * dy + cos_lat * dz
    up = cos_lat * cos_lon * dx + cos_lat * sin_lon * dy + sin_lat * dz
    return Look(
        az=math.degrees(math.atan2(east, north)) % 360,
        el=math.degrees(math.asin(up / rng)),
        range_km=rng,
        range_rate=(dx * vx + dy * vy + dz * v[2]) / rng,
    )


class Orbit:
    """One satellite's orbit, from the OMM fields CelesTrak serves."""

    def __init__(self, fields: dict[str, str]) -> None:
        from sgp4 import omm
        from sgp4.api import Satrec

        self._satrec = Satrec()
        omm.initialize(self._satrec, fields)
        self.epoch = datetime.fromisoformat(fields["EPOCH"]).replace(tzinfo=UTC)

    def look(self, observer: Position, when: datetime) -> Look:
        jd, fr = julian_date(when)
        error, r, v = self._satrec.sgp4(jd, fr)
        if error:
            raise ValueError(f"SGP4 error {error}")
        return look_from_teme(r, v, gmst(jd, fr), observer)


# ── Passes ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Pass:
    aos: datetime  # rises (or the start of the search, if it was already up)
    los: datetime  # sets (or the end of the search, if it is still up then)
    max_el: float
    aos_az: float


def _crossing(orbit: Tracked, observer: Position, low: datetime, high: datetime) -> datetime:
    """The moment between *low* and *high* when the satellite crosses the horizon (±0.5 s)."""
    rising = orbit.look(observer, high).el > 0
    while (high - low).total_seconds() > 0.5:
        mid = low + (high - low) / 2
        if (orbit.look(observer, mid).el > 0) == rising:
            high = mid
        else:
            low = mid
    return high


def _peak(orbit: Tracked, observer: Position, low: datetime, high: datetime) -> float:
    """Highest elevation between *low* and *high*, which bracket one maximum."""
    while (high - low).total_seconds() > 1:
        third = (high - low) / 3
        a, b = low + third, high - third
        if orbit.look(observer, a).el < orbit.look(observer, b).el:
            low = a
        else:
            high = b
    return orbit.look(observer, low + (high - low) / 2).el


def find_passes(
    orbit: Tracked,
    observer: Position,
    start: datetime,
    *,
    hours: float = 24,
    min_elevation: float = 0,
    step: float = 30,
) -> list[Pass]:
    """Passes from *start* on that reach *min_elevation* degrees."""
    passes: list[Pass] = []
    end = start + timedelta(hours=hours)
    delta = timedelta(seconds=step)

    prev = start
    prev_el = orbit.look(observer, start).el
    aos = start if prev_el > 0 else None
    best_t, best_el = start, prev_el

    def close(aos_at: datetime, los: datetime) -> None:
        max_el = max(
            best_el,
            _peak(orbit, observer, max(aos_at, best_t - delta), min(los, best_t + delta)),
        )
        if max_el >= min_elevation:
            passes.append(Pass(aos_at, los, max_el, orbit.look(observer, aos_at).az))

    while prev < end:
        t = min(prev + delta, end)
        el = orbit.look(observer, t).el
        if aos is None and el > 0:
            aos = _crossing(orbit, observer, prev, t)
            best_t, best_el = t, el
        elif aos is not None:
            if el <= 0:
                close(aos, _crossing(orbit, observer, prev, t))
                aos = None
            elif el > best_el:
                best_t, best_el = t, el
        prev = t
    if aos is not None:
        close(aos, end)
    return passes


# ── Orbit data ───────────────────────────────────────────────────────────────


def cache_dir() -> Path:
    """Per-user cache directory for rigtop."""
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "rigtop"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "rigtop"


_REQUIRED_FIELDS = (
    "EPOCH",
    "MEAN_MOTION",
    "ECCENTRICITY",
    "INCLINATION",
    "RA_OF_ASC_NODE",
    "ARG_OF_PERICENTER",
    "MEAN_ANOMALY",
    "BSTAR",
)


def parse_elements(text: str, norad: int) -> dict[str, str]:
    """The OMM fields of satellite *norad* from a CelesTrak CSV reply (ValueError if bad)."""
    for row in csv.DictReader(io.StringIO(text)):
        if row.get("NORAD_CAT_ID") != str(norad):
            continue
        fields = {k: v for k, v in row.items() if isinstance(k, str) and isinstance(v, str)}
        if missing := [k for k in _REQUIRED_FIELDS if not fields.get(k)]:
            raise ValueError(f"orbit data for {norad} lacks {', '.join(missing)}")
        datetime.fromisoformat(fields["EPOCH"])
        if not all(math.isfinite(float(fields[k])) for k in _REQUIRED_FIELDS[1:]):
            raise ValueError(f"orbit data for {norad} is not finite")
        return fields
    raise ValueError(f"no orbit data for satellite {norad}")


class ElementStore:
    """Orbits from CelesTrak, cached on disk so passes still work offline in the field.

    CelesTrak updates every 2 hours, asks clients to fetch only what they use, and to stop
    at any HTTP error.  So: only the listed satellites, at most twice a day (across
    restarts), and an HTTP error pauses every request for as long as a good answer would.
    """

    URL = "https://celestrak.org/NORAD/elements/gp.php?CATNR={norad}&FORMAT=csv"
    MAX_AGE = 12 * 3600  # seconds between downloads of one satellite
    RETRY = 30 * 60  # seconds before trying again when offline

    def __init__(self, norads: Iterable[int], path: Path | None = None) -> None:
        self._norads = sorted(set(norads))
        self._path = path or cache_dir() / "orbits.json"
        self._lock = threading.Lock()  # refresh() and get() run on different threads
        self._orbits: dict[int, Orbit] = {}
        self._checked: dict[int, float] = {}  # last answer, good or bad, per satellite
        self._raw: dict[int, dict[str, str]] = {}
        self._paused_until = 0.0
        self.error = ""
        self._load()

    def get(self, norad: int) -> Orbit | None:
        with self._lock:
            return self._orbits.get(norad)

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._paused_until = float(data.get("paused_until", 0))
            entries = dict(data["orbits"])
            checked = {int(n): float(t) for n, t in dict(data["checked"]).items()}
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("Ignoring unreadable orbit cache {}: {}", self._path, e)
            return
        for norad in self._norads:
            if str(norad) not in entries:
                if norad in checked:
                    self._checked[norad] = checked[norad]
                continue
            try:
                self._add(norad, dict(entries[str(norad)]))
                self._checked[norad] = checked[norad]
            except (ValueError, KeyError, TypeError) as e:
                logger.warning("Ignoring cached orbit of {}: {}", norad, e)

    def _add(self, norad: int, fields: dict[str, str]) -> None:
        orbit = Orbit(fields)
        with self._lock:
            self._orbits[norad] = orbit
            self._raw[norad] = fields

    def _save(self) -> None:
        data = {
            "paused_until": self._paused_until,
            "checked": self._checked,
            "orbits": self._raw,
        }
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as e:
            logger.warning("Cannot write orbit cache {}: {}", self._path, e)

    def _download(self, norad: int) -> str:
        with urllib.request.urlopen(self.URL.format(norad=norad), timeout=10) as resp:
            return resp.read(100_000).decode("utf-8")

    def refresh(self, now: float | None = None) -> float:
        """Download what is due.  Returns the number of seconds until the next call."""
        now = time.time() if now is None else now
        if now < self._paused_until:
            self.error = "CelesTrak refused the last request; using saved orbits"
            return self._paused_until - now
        due = [n for n in self._norads if now - self._checked.get(n, -math.inf) >= self.MAX_AGE]
        if not due:
            oldest = min((self._checked[n] for n in self._norads), default=now)
            return max(60.0, oldest + self.MAX_AGE - now)
        self.error = ""
        for norad in due:
            try:
                self._add(norad, parse_elements(self._download(norad), norad))
                self._checked[norad] = now
            except urllib.error.HTTPError as e:
                logger.error("CelesTrak answered HTTP {} for satellite {}", e.code, norad)
                self.error = f"CelesTrak: HTTP {e.code}"
                self._paused_until = now + self.MAX_AGE
                break
            except (OSError, http.client.HTTPException) as e:
                logger.warning("Orbit download failed: {}", e)
                self.error = "no orbit update (offline?)"
                break
            except ValueError as e:
                logger.warning("Orbit data rejected: {}", e)
                self.error = str(e)
                self._checked[norad] = now  # asking again soon would not change the answer
        self._save()
        if self._paused_until > now:
            return self.MAX_AGE
        return self.RETRY if self.error else 60.0
