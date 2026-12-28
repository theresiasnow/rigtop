"""The real SGP4 behind Orbit, against the published verification values."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from rigtop.satellites import Orbit, find_passes, gmst, julian_date, look_from_teme
from rigtop.sources import Position

STOCKHOLM = Position(lat=59.33, lon=18.07)
BASE = {
    "EPHEMERIS_TYPE": "0",
    "CLASSIFICATION_TYPE": "U",
    "ELEMENT_SET_NO": "999",
    "MEAN_MOTION_DDOT": "0",
}
# Vanguard 1, the first case of the SGP4 verification set (AIAA 2006-6753).
VANGUARD = BASE | {
    "OBJECT_NAME": "VANGUARD 1",
    "OBJECT_ID": "1958-002B",
    "NORAD_CAT_ID": "5",
    "EPOCH": "2000-06-27T18:50:19.733568",
    "MEAN_MOTION": "10.82419157",
    "ECCENTRICITY": ".1859667",
    "INCLINATION": "34.2682",
    "RA_OF_ASC_NODE": "348.7242",
    "ARG_OF_PERICENTER": "331.7664",
    "MEAN_ANOMALY": "19.3264",
    "BSTAR": ".28098E-4",
    "MEAN_MOTION_DOT": ".23E-6",
    "REV_AT_EPOCH": "41366",
}
ISS = BASE | {
    "OBJECT_NAME": "ISS (ZARYA)",
    "OBJECT_ID": "1998-067A",
    "NORAD_CAT_ID": "25544",
    "EPOCH": "2026-12-27T15:16:57.428256",
    "MEAN_MOTION": "15.50019224",
    "ECCENTRICITY": ".00065181",
    "INCLINATION": "51.6323",
    "RA_OF_ASC_NODE": "62.597",
    "ARG_OF_PERICENTER": "173.8499",
    "MEAN_ANOMALY": "186.2571",
    "BSTAR": ".99677441E-4",
    "MEAN_MOTION_DOT": ".5241E-4",
    "REV_AT_EPOCH": "60174",
}


def test_matches_the_published_position():
    orbit = Orbit(VANGUARD)
    assert orbit.epoch == datetime(2000, 6, 27, 18, 50, 19, 733568, tzinfo=UTC)
    published = look_from_teme(
        (7022.46529266, -1400.08296755, 0.03995155),
        (1.893841015, 6.405893759, 4.534807250),
        gmst(*julian_date(orbit.epoch)),
        STOCKHOLM,
    )
    look = orbit.look(STOCKHOLM, orbit.epoch)
    assert look.range_km == pytest.approx(published.range_km, abs=0.05)
    assert look.az == pytest.approx(published.az, abs=0.001)
    assert look.el == pytest.approx(published.el, abs=0.001)
    assert look.range_rate == pytest.approx(published.range_rate, abs=1e-4)


def test_iss_passes_look_like_iss_passes():
    orbit = Orbit(ISS)
    passes = find_passes(orbit, STOCKHOLM, orbit.epoch, hours=24)
    assert 4 <= len(passes) <= 8
    assert all(timedelta(0) < p.los - p.aos < timedelta(minutes=12) for p in passes)
    for p in passes:
        rising, setting = orbit.look(STOCKHOLM, p.aos), orbit.look(STOCKHOLM, p.los)
        assert rising.range_rate < 0 < setting.range_rate
        assert math.hypot(rising.range_rate, setting.range_rate) < 11
