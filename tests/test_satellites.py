"""Geometry, pass prediction and the orbit cache (no network; orbits are synthetic)."""

from __future__ import annotations

import json
import math
import urllib.error
from datetime import UTC, datetime, timedelta

import pytest

from rigtop import satellites as sats
from rigtop.config import SatChannelConfig, load_config
from rigtop.sources import Position

STOCKHOLM = Position(lat=59.33, lon=18.07)
START = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
CSV = (
    "OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,"
    "ARG_OF_PERICENTER,MEAN_ANOMALY,EPHEMERIS_TYPE,CLASSIFICATION_TYPE,NORAD_CAT_ID,"
    "ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,MEAN_MOTION_DOT,MEAN_MOTION_DDOT\n"
    "ISS (ZARYA),1998-067A,2026-12-27T15:16:57.428256,15.50019224,.00065181,51.6323,62.597,"
    "173.8499,186.2571,0,U,25544,999,60174,.99677441E-4,.5241E-4,0\n"
)


class CircularOrbit:
    """An ISS-like circular orbit in the inertial frame."""

    RADIUS = 6798.0
    INCLINATION = math.radians(51.6)

    def __init__(self) -> None:
        self.calls = 0

    def look(self, observer: Position, when: datetime) -> sats.Look:
        self.calls += 1
        n = math.sqrt(398600.4418 / self.RADIUS**3)
        u = n * (when - START).total_seconds()
        ci, si = math.cos(self.INCLINATION), math.sin(self.INCLINATION)
        r = [self.RADIUS * x for x in (math.cos(u), math.sin(u) * ci, math.sin(u) * si)]
        v = [self.RADIUS * n * x for x in (-math.sin(u), math.cos(u) * ci, math.cos(u) * si)]
        return sats.look_from_teme(r, v, sats.gmst(*sats.julian_date(when)), observer)


class TestGeometry:
    def test_sidereal_time_matches_published_values(self):
        # Vallado, example 3-5; and the J2000 epoch.
        when = datetime(1992, 8, 20, 12, 14, tzinfo=UTC)
        assert math.degrees(sats.gmst(*sats.julian_date(when))) == pytest.approx(
            152.578788, abs=1e-5
        )
        j2000 = datetime(2000, 1, 1, 12, tzinfo=UTC)
        assert sum(sats.julian_date(j2000)) == 2451545.0
        assert math.degrees(sats.gmst(*sats.julian_date(j2000))) == pytest.approx(
            280.46062, abs=1e-4
        )

    def test_directions(self):
        here = Position(lat=0, lon=0)
        # Straight up, then the same height moved towards north and east.
        assert sats.look_from_teme((7378.137, 0, 0), (0, 0, 0), 0, here).el == pytest.approx(90)
        assert sats.look_from_teme((7000, 0, 500), (0, 0, 0), 0, here).az == pytest.approx(0)
        assert sats.look_from_teme((7000, 500, 0), (0, 0, 0), 0, here).az == pytest.approx(90)
        assert sats.look_from_teme((-7000, 0, 1), (0, 0, 0), 0, here).el < 0

    def test_geostationary_has_no_doppler(self):
        r = 42164.17
        look = sats.look_from_teme((r, 0, 0), (0, r * 7.292115e-5, 0), 0, STOCKHOLM)
        assert look.range_rate == pytest.approx(0, abs=1e-6)

    def test_range_rate_is_the_derivative_of_range(self):
        orbit = CircularOrbit()
        for minute in range(0, 200, 7):
            t = START + timedelta(minutes=minute)
            h = timedelta(milliseconds=500)
            slope = orbit.look(STOCKHOLM, t + h).range_km - orbit.look(STOCKHOLM, t - h).range_km
            assert orbit.look(STOCKHOLM, t).range_rate == pytest.approx(slope, abs=1e-3)

    def test_doppler_sign_and_size(self):
        assert sats.doppler_shift(437.825e6, -7.0) == pytest.approx(10_223, abs=1)
        assert sats.doppler_shift(437.825e6, 7.0) < 0


class TestPasses:
    def test_every_pass_is_found_and_bounded(self):
        orbit = CircularOrbit()
        passes = sats.find_passes(orbit, STOCKHOLM, START, hours=24)
        assert 4 <= len(passes) <= 9
        second = timedelta(seconds=1)
        for p in passes:
            assert (
                orbit.look(STOCKHOLM, p.aos - second).el
                < 0
                < orbit.look(STOCKHOLM, p.aos + second).el
            )
            assert (
                orbit.look(STOCKHOLM, p.los - second).el
                > 0
                > orbit.look(STOCKHOLM, p.los + second).el
            )
            n = int((p.los - p.aos).total_seconds())
            highest = max(orbit.look(STOCKHOLM, p.aos + timedelta(seconds=s)).el for s in range(n))
            assert p.max_el == pytest.approx(highest, abs=0.05)

    def test_brute_force_sees_no_other_pass(self):
        orbit = CircularOrbit()
        passes = sats.find_passes(orbit, STOCKHOLM, START, hours=24)
        for s in range(0, 86400, 20):
            t = START + timedelta(seconds=s)
            up = orbit.look(STOCKHOLM, t).el > 0.1
            assert not up or any(p.aos <= t <= p.los for p in passes)

    def test_low_passes_are_hidden(self):
        everything = sats.find_passes(CircularOrbit(), STOCKHOLM, START)
        high = sats.find_passes(CircularOrbit(), STOCKHOLM, START, min_elevation=20)
        assert high == [p for p in everything if p.max_el >= 20]
        assert 0 < len(high) < len(everything)

    def test_a_pass_in_progress_starts_now(self):
        orbit = CircularOrbit()
        first = sats.find_passes(orbit, STOCKHOLM, START)[0]
        middle = first.aos + (first.los - first.aos) / 2
        again = sats.find_passes(orbit, STOCKHOLM, middle)[0]
        assert again.aos == middle
        assert abs((again.los - first.los).total_seconds()) < 1


class TestChannels:
    def test_user_channel_replaces_and_adds(self):
        merged = sats.merge_channels(
            [
                SatChannelConfig(sat="iss", norad=25544, name="APRS", freq=145.825),
                SatChannelConfig(sat="NEW", norad=99999, freq=435.1),
            ]
        )
        assert sats.find_channel(merged, "ISS").freq == 145.825
        assert sats.find_channel(merged, "new").norad == 99999
        assert len(merged) == len(sats.DEFAULT_CHANNELS) + 1

    def test_unknown(self):
        assert sats.find_channel(sats.DEFAULT_CHANNELS, "ISS", "nope") is None

    def test_toml(self, tmp_path):
        f = tmp_path / "rigtop.toml"
        f.write_text(
            "[satellites]\nshow = true\nmin_elevation = 5\n"
            '[[satellites.channel]]\nsat = "ISS"\nnorad = 25544\nname = "aprs"\nfreq = 145.825\n',
            encoding="utf-8",
        )
        cfg = load_config(f).satellites
        assert (cfg.show, cfg.min_elevation, cfg.channel[0].freq) == (True, 5, 145.825)


class TestParse:
    def test_reads_celestrak_csv(self):
        fields = sats.parse_elements(CSV, 25544)
        assert fields["MEAN_MOTION"] == "15.50019224"

    @pytest.mark.parametrize(
        "text",
        [
            "No GP data found",
            "",
            "<html>busy</html>",
            CSV.replace("15.50019224", ""),
            CSV.replace("15.50019224", "nan"),
            CSV.replace("2026-12-27T", "yesterday"),
        ],
    )
    def test_rejects_anything_else(self, text):
        with pytest.raises(ValueError):
            sats.parse_elements(text, 25544)


class FakeOrbit:
    def __init__(self, fields):
        self.epoch = datetime.fromisoformat(fields["EPOCH"]).replace(tzinfo=UTC)


class TestStore:
    @pytest.fixture
    def make(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sats, "Orbit", FakeOrbit)
        asked = []

        def _make(answer, norads=(25544,)):
            store = sats.ElementStore(norads, tmp_path / "sub" / "orbits.json")

            def download(norad):
                asked.append(norad)
                if isinstance(answer, Exception):
                    raise answer
                return answer

            store._download = download
            return store

        _make.asked = asked
        return _make

    def test_downloads_once_then_uses_the_cache_across_restarts(self, make):
        store = make(CSV)
        store.refresh(1000.0)
        assert store.get(25544) is not None
        again = make(CSV)
        assert again.get(25544) is not None  # offline: from disk
        assert again.refresh(1000.0 + 3600) == pytest.approx(sats.ElementStore.MAX_AGE - 3600)
        assert make.asked == [25544]
        again.refresh(1000.0 + sats.ElementStore.MAX_AGE)
        assert make.asked == [25544, 25544]

    def test_http_error_stops_all_requests_even_after_a_restart(self, make):
        refused = urllib.error.HTTPError("u", 403, "Forbidden", None, None)
        store = make(refused, norads=(25544, 27607))
        store.refresh(1000.0)
        assert "403" in store.error
        assert make.asked == [25544]  # not the second satellite
        again = make(CSV, norads=(25544, 27607))
        again.refresh(1000.0 + 3600)
        assert make.asked == [25544]

    def test_offline_keeps_the_old_orbit_and_retries_later(self, make):
        make(CSV).refresh(1000.0)
        store = make(urllib.error.URLError("no network"))
        later = 1000.0 + sats.ElementStore.MAX_AGE
        assert store.refresh(later) == sats.ElementStore.RETRY
        assert store.get(25544) is not None
        assert store.error

    def test_a_satellite_without_data_is_not_asked_for_again_soon(self, make):
        make("No GP data found").refresh(1000.0)
        make("No GP data found").refresh(1000.0 + 3600)
        assert make.asked == [25544]

    @pytest.mark.parametrize("junk", ["", "[]", "{}", '{"orbits": 3}', '{"orbits": {"25544": {}}}'])
    def test_broken_cache_is_ignored(self, make, tmp_path, junk):
        path = tmp_path / "sub" / "orbits.json"
        path.parent.mkdir()
        path.write_text(junk, encoding="utf-8")
        store = make(CSV)
        assert store.get(25544) is None
        store.refresh(1000.0)
        assert store.get(25544) is not None
        assert json.loads(path.read_text(encoding="utf-8"))["orbits"]
