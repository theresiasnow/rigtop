"""Posting the rig's own fix to aprsd: what is posted, when, and what never is.

Everything runs against the loopback fake aprsd (`tests/fake_aprsd_position.py`, which mirrors
`POST /v1/position` of the merged aprsd contract) or a stub `post`. The monotonic and wall
clocks are injected, so cadence and freshness are exact and nothing sleeps.
"""

from __future__ import annotations

import functools
import json
import math
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import rigtop.app as app_module
import rigtop.cli as cli
from rigtop.config import AprsdConfig, Config
from rigtop.sinks.position_picker import PositionLine
from rigtop.sinks.tui import RigtopApp
from rigtop.sources import Position, rig_own_fix
from rigtop.sources.aprsd import MAX_BACKOFF, AprsdRefused
from rigtop.sources.aprsd_position import AprsdPosition
from rigtop.sources.aprsd_rigfix import (
    CLOCK,
    CLOCK_TOLERANCE,
    HELD,
    HELD_FIX_MIN,
    HELD_FIX_POSTS,
    HELD_TEXT,
    MAX_FIX_AGE,
    MIN_POST_INTERVAL,
    NO_FIX_NOTE,
    POSTING,
    REFUSED,
    UNAVAILABLE,
    WAITING,
    FixPostView,
    RigFixPoster,
    clean_fix,
    console_note,
    post_position,
)
from tests.fake_aprsd_position import LAT, LON, TOKEN, FakePositionAprsd, dead_url, wait_for
from tests.test_app import FakeRig

WALL0 = datetime(2026, 12, 20, 12, 0, 0, 700000, tzinfo=UTC)  # a sub-second part on purpose
FIX = Position(LAT, LON, alt=12.5)


class Clock:
    """One fake time: `mono` for durations and `wall()` for the UTC time of a reading."""

    def __init__(self) -> None:
        self.mono = 1000.0

    def __call__(self) -> float:
        return self.mono

    def wall(self) -> datetime:
        return WALL0 + timedelta(seconds=self.mono - 1000.0)

    def advance(self, seconds: float) -> None:
        self.mono += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def aprsd(clock):
    with FakePositionAprsd() as srv:
        srv.wall = clock.wall  # aprsd judges freshness on the same clock the poster stamps with
        yield srv


def poster(srv, clock, url=None, **kw) -> RigFixPoster:
    kw.setdefault("interval", 5.0)
    return RigFixPoster(
        url or srv.url,
        kw.pop("token", TOKEN),
        kw.pop("source", "ic705"),
        clock=clock,
        wall=clock.wall,
        **kw,
    )


def drift(pos: Position, i: int) -> Position:
    """*pos* moved by a metre-or-less: a live receiver's position is never bit-for-bit constant
    (the poster stops posting a position that does not change for a minute)."""
    return Position(pos.lat, pos.lon + i * 1e-7, alt=pos.alt)


def run_for(p: RigFixPoster, clock: Clock, seconds: float, *, offer=None, tick=1.0) -> None:
    """Drive `step()` the way the worker thread would, with time moving *tick* per step.

    *offer* is a position the rig keeps reporting, with the jitter of a real receiver.
    """
    end = clock.mono + seconds
    n = 0
    while clock.mono < end:
        if offer is not None:
            n += 1
            p.offer(drift(offer, n))
        p.step()
        clock.advance(tick)


class TestCleanFix:
    @pytest.mark.parametrize(
        "pos",
        [
            None,
            Position(math.nan, 18.0),
            Position(59.0, math.inf),
            Position(-math.inf, 18.0),
            Position(90.0001, 18.0),
            Position(-90.5, 18.0),
            Position(59.0, 180.5),
            Position(59.0, -181.0),
            Position(0.0, 0.0),
            Position(True, 18.0),  # a bool is not a coordinate
            Position("59.0", 18.0),
            Position(10**400, 18.0),  # an int too large for a float
        ],
    )
    def test_an_invalid_position_is_not_a_fix(self, pos):
        assert clean_fix(pos) is None

    def test_a_valid_fix_passes_with_its_altitude(self):
        assert clean_fix(Position(59.5, -18.25, alt=12.0)) == (59.5, -18.25, 12.0)
        assert clean_fix(Position(59.5, -18.25)) == (59.5, -18.25, None)

    def test_zero_on_one_axis_is_a_fix_and_the_limits_are_inclusive(self):
        assert clean_fix(Position(0.0, 18.0)) is not None
        assert clean_fix(Position(90.0, -180.0)) is not None

    @pytest.mark.parametrize("alt", [-1000.1, 100000.1, math.nan, math.inf, "12", True])
    def test_a_bad_altitude_is_left_out_not_the_whole_fix(self, alt):
        assert clean_fix(Position(59.5, 18.0, alt=alt)) == (59.5, 18.0, None)

    def test_the_altitude_limits_are_inclusive(self):
        assert clean_fix(Position(59.5, 18.0, alt=-1000.0))[2] == -1000.0
        assert clean_fix(Position(59.5, 18.0, alt=100000.0))[2] == 100000.0


class TestPosting:
    def test_posts_the_exact_body_and_headers_after_checking_the_capability(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()

        assert [(m, path) for m, path, _ in aprsd.requests] == [
            ("GET", "/v1"),  # capability check first
            ("POST", "/v1/position"),
        ]
        assert aprsd.posts() == [
            {
                "lat": LAT,
                "lon": LON,
                "time": "2026-12-20T12:00:00Z",  # whole seconds, UTC, Z
                "source": "ic705",
                "kind": "local",
                "alt": 12.5,
            }
        ]
        headers = {k.lower(): v for k, v in aprsd.post_headers[0].items()}
        assert headers["authorization"] == f"Bearer {TOKEN}"
        assert headers["content-type"] == "application/json"
        assert json.loads(aprsd.post_raw[0]) == aprsd.posts()[0]
        assert aprsd.held["ic705"]["lat"] == LAT  # aprsd really accepted it
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    def test_the_time_is_when_the_position_was_read_not_when_it_was_posted(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)  # read at 12:00:00.7
        clock.advance(4.0)  # the worker gets to it four seconds later
        p.step()
        assert aprsd.posts()[0]["time"] == "2026-12-20T12:00:00Z"

    def test_the_altitude_is_left_out_when_the_rig_gave_none(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(Position(LAT, LON))
        p.step()
        assert "alt" not in aprsd.posts()[0]

    def test_the_source_name_is_the_configured_one(self, aprsd, clock):
        aprsd.api_sources = {"radio-1"}
        p = poster(aprsd, clock, source="radio-1")
        p.offer(FIX)
        p.step()
        assert aprsd.posts()[0]["source"] == "radio-1"
        assert p.view().state == POSTING

    @pytest.mark.parametrize("name", ["", "IC705", "ic 705", "-x", "a" * 33, "ic705\n", "é"])
    def test_a_bad_source_name_is_refused_at_construction(self, name, clock):
        with pytest.raises(ValueError):
            RigFixPoster("http://127.0.0.1:9", "t", name, clock=clock)

    def test_the_latest_reading_wins_the_single_slot(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(Position(10.0, 10.0))
        clock.advance(1.0)
        p.offer(Position(20.0, 20.0))
        p.step()
        assert [(b["lat"], b["lon"]) for b in aprsd.posts()] == [(20.0, 20.0)]


class TestNothingToPost:
    def test_no_fix_means_no_request_at_all(self, aprsd, clock):
        p = poster(aprsd, clock)
        run_for(p, clock, 30)
        assert aprsd.requests == []  # not even the capability check
        assert p.view() == FixPostView(WAITING, "no rig fix to post to aprsd")

    def test_a_fix_that_goes_away_is_not_posted_again(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        p.offer(None)  # the rig lost its fix
        run_for(p, clock, 30)
        assert len(aprsd.posts()) == 1
        assert p.view().state == WAITING  # and the line stops claiming that it posts

    def test_an_old_reading_is_not_posted(self, aprsd, clock):
        p = poster(aprsd, clock, max_fix_age=10.0)
        p.offer(FIX)
        clock.advance(10.5)  # the poll loop stalled (rig link down): the reading went stale
        p.step()
        assert aprsd.requests == []
        assert p.view().state == WAITING

    def test_the_default_age_limit_is_well_inside_aprsds_max_age(self):
        assert MAX_FIX_AGE < 30

    @pytest.mark.parametrize(
        "pos",
        [
            Position(math.nan, LON),
            Position(LAT, math.inf),
            Position(91.0, LON),
            Position(LAT, 181.0),
            Position(0.0, 0.0),
        ],
    )
    def test_invalid_numbers_are_never_posted(self, aprsd, clock, pos):
        p = poster(aprsd, clock)
        p.offer(pos)
        run_for(p, clock, 20)
        assert aprsd.requests == []

    def test_an_invalid_reading_replaces_a_good_one_in_the_slot(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.offer(Position(0.0, 0.0))  # the rig now reports its receiver default
        p.step()
        assert aprsd.requests == []

    def test_a_bad_altitude_posts_the_fix_without_it(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(Position(LAT, LON, alt=250000.0))
        p.step()
        assert "alt" not in aprsd.posts()[0]
        assert aprsd.held["ic705"]["lat"] == LAT

    def test_offer_never_raises_whatever_it_is_given(self, aprsd, clock):
        p = poster(aprsd, clock)
        for junk in (object(), "x", 5, SimpleNamespace(lat=1)):
            p.offer(junk)
        p.step()
        assert aprsd.requests == []


class TestHeldPosition:
    """Hamlib's position has no fix status: a radio that lost its lock (or is set to a manual
    position) keeps answering with the same position. Only "it never changes" gives it away."""

    def test_the_bound_is_a_minute_or_twelve_intervals(self):
        assert (HELD_FIX_MIN, HELD_FIX_POSTS) == (60.0, 12)

    def test_an_unchanging_position_stops_being_posted_after_the_bound(self, aprsd, clock, logs):
        p = poster(aprsd, clock)
        states = {}
        for t in range(0, 121):  # a rig polled every second, always answering the same position
            p.offer(FIX)
            p.step()
            states[t] = p.view().state
            clock.advance(1.0)
        assert states[0] == states[60] == POSTING  # up to the bound it is still a fix
        assert states[61] == states[120] == HELD
        assert p.view() == FixPostView(
            HELD, "rig position not changing (no GPS lock?), not posting"
        )
        assert len(aprsd.posts()) == 13  # t = 0, 5, ..., 60: nothing after the bound
        assert [m for m in logs if "not changing" in m] == [
            "aprsd rig fix: rig position not changing (no GPS lock?), not posting"
        ]  # said once

    def test_a_changed_position_resumes_posting_at_once(self, aprsd, clock):
        p = poster(aprsd, clock)
        for _ in range(100):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        assert p.view().state == HELD
        before = len(aprsd.posts())
        p.offer(Position(LAT + 0.0001, LON, alt=12.5))  # the radio's position moved
        p.step()
        assert len(aprsd.posts()) == before + 1  # posted in that very step
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    @pytest.mark.parametrize("which", ["lat", "lon", "alt"])
    def test_a_change_of_any_one_axis_counts(self, aprsd, clock, which):
        p = poster(aprsd, clock)
        for _ in range(100):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        assert p.view().state == HELD
        moved = {"lat": (LAT + 1e-7, LON, 12.5), "lon": (LAT, LON + 1e-7, 12.5)}.get(
            which, (LAT, LON, 12.6)
        )
        p.offer(Position(moved[0], moved[1], alt=moved[2]))
        p.step()
        assert p.view().state == POSTING

    def test_a_jittering_reading_never_trips_it(self, aprsd, clock):
        p = poster(aprsd, clock)
        seen = set()
        for i in range(400):  # 400 s of a stationary receiver whose last digit wobbles
            p.offer(drift(FIX, i))
            p.step()
            seen.add(p.view().state)
            clock.advance(1.0)
        assert seen == {POSTING}
        assert len(aprsd.posts()) == 80

    def test_alternating_between_two_positions_is_not_held(self, aprsd, clock):
        p = poster(aprsd, clock)
        a, b = FIX, Position(LAT + 1e-6, LON, alt=12.5)
        for i in range(200):
            p.offer(a if i % 2 == 0 else b)
            p.step()
            clock.advance(1.0)
        assert p.view().state == POSTING

    def test_gaps_without_a_fix_do_not_reset_the_clock_on_an_unchanged_position(self, aprsd, clock):
        p = poster(aprsd, clock)
        for i in range(100):
            p.offer(FIX if i % 10 else None)  # the rig drops out now and then
            p.step()
            clock.advance(1.0)
        p.offer(FIX)
        p.step()
        assert p.view().state == HELD

    def test_the_bound_scales_with_the_post_interval(self, aprsd, clock):
        p = poster(aprsd, clock, interval=15.0)  # 12 posts of 15 s: 180 s, not 60 s
        states = []
        for _ in range(200):
            p.offer(FIX)
            p.step()
            states.append(p.view().state)
            clock.advance(1.0)
        assert states[179] == POSTING and states[181] == HELD

    def test_held_makes_no_request_while_it_lasts(self, aprsd, clock):
        p = poster(aprsd, clock)
        for _ in range(70):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        seen = len(aprsd.requests)
        for _ in range(60):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        assert len(aprsd.requests) == seen

    def test_a_held_position_that_then_loses_the_reading_says_waiting(self, aprsd, clock):
        p = poster(aprsd, clock)
        for _ in range(70):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        p.offer(None)
        p.step()
        assert p.view().state == WAITING

    def test_leaving_held_while_backing_off_goes_back_to_the_refusal(self, aprsd, clock):
        aprsd.api_sources = set()  # a 409: a minute of backoff
        p = poster(aprsd, clock)
        for _ in range(70):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        assert p.view().state == HELD
        p.offer(drift(FIX, 5))
        p.step()
        assert p.view().state == REFUSED  # the 409 is still the reason nothing is posted

    def test_the_view_has_no_coordinates(self, aprsd, clock):
        p = poster(aprsd, clock)
        for _ in range(70):
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        assert str(LAT) not in p.view().text and HELD_TEXT == p.view().text


class TestCadence:
    def test_one_post_per_interval_each_with_a_newer_reading(self, aprsd, clock):
        p = poster(aprsd, clock, interval=5.0)
        for _ in range(22):  # a rig polled every second for 22 s
            p.offer(FIX)
            p.step()
            clock.advance(1.0)
        times = [b["time"] for b in aprsd.posts()]
        assert len(times) == 5  # t = 0, 5, 10, 15, 20
        assert times == sorted(set(times))  # strictly newer every time: aprsd refuses older
        assert p.view().state == POSTING

    def test_the_same_reading_is_not_posted_twice(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        run_for(p, clock, 20, tick=5.0)  # four cadence ticks, no new reading
        assert len(aprsd.posts()) == 1

    def test_a_new_reading_waits_for_the_cadence(self, aprsd, clock):
        p = poster(aprsd, clock, interval=5.0)
        p.offer(FIX)
        p.step()
        clock.advance(1.0)
        p.offer(FIX)
        delay = p.step()
        assert len(aprsd.posts()) == 1
        assert delay == pytest.approx(4.0)
        clock.advance(4.0)
        p.offer(FIX)
        p.step()
        assert len(aprsd.posts()) == 2

    @pytest.mark.parametrize("asked", [0.0, 0.1, 1.9, -5.0])
    def test_it_is_never_faster_than_two_seconds(self, aprsd, clock, asked):
        p = poster(aprsd, clock, interval=asked)
        for _ in range(9):
            p.offer(FIX)
            p.step()
            clock.advance(0.5)
        # 4.5 s of fake time at a 2 s floor: posts at 0, 2 and 4 s, never more
        assert len(aprsd.posts()) == 3
        assert MIN_POST_INTERVAL == 2.0

    def test_a_wall_clock_that_steps_back_never_posts_an_older_time(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        clock.advance(5.0)
        back = WALL0 - timedelta(seconds=30)
        p._wall = lambda: back  # NTP stepped the clock back
        p.offer(drift(FIX, 1))
        p.step()
        assert len(aprsd.posts()) == 1  # nothing older than what aprsd holds is sent
        # ... and the line does not go on claiming that it posts
        assert p.view() == FixPostView(CLOCK, "rig fix not posted: host clock went back")

    def test_posting_resumes_once_readings_are_newer_than_the_last_post(self, aprsd, clock, logs):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()  # posted at 12:00:00
        p._wall = lambda: WALL0 - timedelta(seconds=30)
        for i in range(1, 4):  # three polls with the clock back: said once, nothing posted
            clock.advance(5.0)
            p.offer(drift(FIX, i))
            p.step()
        assert p.view().state == CLOCK and len(aprsd.posts()) == 1
        assert len([m for m in logs if "host clock" in m]) == 1
        p._wall = clock.wall  # the clock is right again: this reading is newer than the post
        clock.advance(5.0)
        p.offer(drift(FIX, 9))
        p.step()
        assert len(aprsd.posts()) == 2
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    def test_a_small_step_back_inside_the_tolerance_is_ignored_not_reported(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        clock.advance(5.0)
        p._wall = lambda: WALL0 - timedelta(seconds=CLOCK_TOLERANCE - 1)
        p.offer(drift(FIX, 1))
        p.step()
        assert len(aprsd.posts()) == 1
        assert p.view().state == POSTING

    def test_the_host_clock_going_back_is_not_a_missing_fix_either(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        clock.advance(5.0)
        p._wall = lambda: WALL0 - timedelta(seconds=30)
        p.offer(drift(FIX, 1))
        p.step()
        p.offer(None)  # then the fix goes: the line must say so, not keep blaming the clock
        p.step()
        assert p.view().state == WAITING

    def test_the_real_thread_posts_on_cadence_and_the_server_sees_it(self, aprsd):
        p = RigFixPoster(aprsd.url, TOKEN, "ic705", 2.0)
        aprsd.wall = lambda: datetime.now(UTC)
        p.offer(FIX)
        p.start()
        try:
            end = time.monotonic() + 3.0
            while time.monotonic() < end:  # a rig polled four times a second
                p.offer(FIX)
                time.sleep(0.25)
        finally:
            p.stop(wait=2.0)
        gaps = [b - a for a, b in zip(aprsd.post_times, aprsd.post_times[1:], strict=False)]
        assert len(aprsd.post_times) == 2  # at the start and ~2 s later: not one per reading
        assert all(g >= 1.9 for g in gaps)


class TestRefusals:
    def test_409_says_it_once_and_backs_off(self, aprsd, clock, logs):
        aprsd.api_sources = set()  # aprsd has no api-type source with this name
        p = poster(aprsd, clock)
        p.offer(FIX)
        run_for(p, clock, 50, offer=FIX)
        assert p.view() == FixPostView(
            REFUSED, "aprsd refused: no api-type position source named ic705"
        )
        assert len(aprsd.posts()) == 1  # 50 s later it has still asked only once
        ours = [m for m in logs if "rig fix" in m]
        assert ours == ["aprsd rig fix: aprsd refused: no api-type position source named ic705"]

    def test_409_is_retried_slowly_and_recovers_when_aprsd_is_configured(self, aprsd, clock):
        aprsd.api_sources = set()
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        aprsd.api_sources = {"ic705"}  # the operator fixed aprsd's config
        run_for(p, clock, MAX_BACKOFF - 1, offer=FIX)
        assert len(aprsd.posts()) == 1
        run_for(p, clock, 3, offer=FIX)
        assert len(aprsd.posts()) == 2
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    def test_401_names_the_token_and_backs_off_exponentially(self, aprsd, clock):
        p = poster(aprsd, clock, token="wrong")
        p.offer(FIX)
        delays = []
        for i in range(4):
            delays.append(p.step())
            clock.advance(delays[-1])
            p.offer(drift(FIX, i))
        assert p.view() == FixPostView(
            REFUSED, "aprsd refused: token rejected (check [aprsd] token)"
        )
        assert delays == [10.0, 20.0, 40.0, 60.0]  # doubling, capped at MAX_BACKOFF
        assert aprsd.posts() == []  # nothing ever reached the position handler

    @pytest.mark.parametrize(
        ("code", "shown"),
        [("invalid_fix", "invalid_fix"), ("invalid_request", "invalid_request"), ("", "invalid")],
    )
    def test_422_shows_aprsds_code_only_and_retries_on_the_normal_cadence(
        self, aprsd, clock, code, shown
    ):
        aprsd.post_status, aprsd.post_code = 422, code
        p = poster(aprsd, clock)
        p.offer(FIX)
        delay = p.step()
        assert p.view() == FixPostView(REFUSED, f"aprsd refused the rig fix ({shown})")
        assert delay == 5.0  # the post interval: a refused reading is not an outage

    def test_422_does_not_double_the_delay_and_each_retry_is_a_new_reading(
        self, aprsd, clock, logs
    ):
        aprsd.post_status, aprsd.post_code = 422, "invalid_fix"
        p = poster(aprsd, clock)
        delays = []
        for i in range(5):
            p.offer(drift(FIX, i))
            delays.append(p.step())
            clock.advance(delays[-1])
        assert delays == [5.0] * 5  # a transport failure would give 10, 20, 40, 60
        assert len(aprsd.posts()) == 5  # one per new reading
        assert [m for m in logs if "refused the rig fix" in m] == [
            "aprsd rig fix: aprsd refused the rig fix (invalid_fix)"
        ]  # said once per change, not per attempt

    def test_a_refused_reading_is_not_sent_again_but_the_next_one_is(self, aprsd, clock):
        aprsd.post_status, aprsd.post_code = 422, "invalid_fix"
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        for _ in range(4):  # no new reading for 20 s: the refused one is not re-sent
            clock.advance(5.0)
            p.step()
        assert len(aprsd.posts()) == 1
        aprsd.post_status = None
        p.offer(drift(FIX, 1))
        p.step()
        assert len(aprsd.posts()) == 2
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    def test_a_transport_failure_still_backs_off_after_a_422_streak(self, aprsd, clock):
        aprsd.post_status, aprsd.post_code = 422, "invalid_fix"
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        aprsd.post_status = 503
        clock.advance(5.0)
        p.offer(drift(FIX, 1))
        assert p.step() == 10.0  # the first outage failure: the doubling starts here

    def test_a_source_with_a_shorter_max_age_is_refused_visibly_then_recovers(self, aprsd, clock):
        """aprsd judges an api post against that source's own max_age (max_age_for), which the
        poster cannot see: it limits itself to MAX_FIX_AGE only. A reading older than the
        source's window is refused (422), shown, retried on the normal cadence with the next
        reading, and the source recovers. (aprsd drops that source's earlier fix on such a
        post, but one this old has aged out of an 8 s window by then anyway.)"""
        aprsd.source_max_age = {"ic705": 8.0}
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()  # a fresh fix: accepted
        assert "ic705" in aprsd.held
        clock.advance(4.0)
        p.offer(drift(FIX, 1))  # read here ...
        clock.advance(9.5)  # ... the poll loop stalls, the worker gets to it 9.5 s later
        delay = p.step()
        assert aprsd.held == {}  # refused for being older than 8 s
        assert p.view() == FixPostView(REFUSED, "aprsd refused the rig fix (invalid_fix)")
        assert delay == 5.0
        clock.advance(1.0)
        p.offer(drift(FIX, 2))  # the poll loop is back: a new, fresh reading
        clock.advance(4.0)
        p.step()
        assert "ic705" in aprsd.held
        assert p.view() == FixPostView(POSTING, "posting rig fix to aprsd as ic705")

    def test_the_default_source_window_accepts_the_same_old_reading(self, aprsd, clock):
        p = poster(aprsd, clock)  # no per-source override: aprsd's default 30 s
        p.offer(FIX)
        clock.advance(9.5)
        p.step()
        assert p.view().state == POSTING

    def test_text_from_aprsd_never_reaches_the_line(self, aprsd, clock):
        aprsd.post_status, aprsd.post_code = 422, "x\x1b[31m<script>" + "y" * 200
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        text = p.view().text
        assert "\x1b" not in text and "<" not in text and len(text) < 80

    @pytest.mark.parametrize("status", [500, 502, 503])
    def test_5xx_backs_off(self, aprsd, clock, status):
        aprsd.post_status = status
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        assert p.view() == FixPostView(REFUSED, f"aprsd refused: HTTP {status}")
        for _ in range(3):  # inside the backoff: no new request
            clock.advance(1.0)
            p.offer(FIX)
            p.step()
        assert len(aprsd.posts()) == 1

    def test_the_old_aprsd_without_position_capability_gets_no_post(self, aprsd, clock):
        aprsd.capabilities = ["messages"]
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        assert aprsd.posts() == []
        assert p.view() == FixPostView(REFUSED, "aprsd has no position support (old aprsd?)")

    def test_an_incompatible_api_version_is_a_refusal_not_a_crash(self, aprsd, clock):
        aprsd.api_version = "2"
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        assert aprsd.posts() == []
        assert p.view().state == REFUSED

    def test_a_recovery_after_an_outage_reposts_a_fresh_fix(self, aprsd, clock):
        aprsd.post_status = 503
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        aprsd.post_status = None
        run_for(p, clock, 25, offer=FIX)
        assert p.view().state == POSTING
        assert len(aprsd.held) == 1


class TestUnreachable:
    def test_connection_refused_backs_off_with_one_line(self, clock, logs):
        p = RigFixPoster(dead_url(), TOKEN, "ic705", 5.0, clock=clock, wall=clock.wall)
        p.offer(FIX)
        delays = []
        for i in range(3):
            delays.append(p.step())
            clock.advance(delays[-1])
            p.offer(drift(FIX, i))
        assert p.view() == FixPostView(UNAVAILABLE, "rig fix not posted: aprsd unreachable")
        assert delays == [10.0, 20.0, 40.0]
        assert len([m for m in logs if "rig fix" in m]) == 1

    def test_a_timeout_is_bounded_and_says_so(self, aprsd, clock):
        aprsd.post_delay = 1.0
        p = poster(aprsd, clock, post=functools.partial(post_position, timeout=0.2))
        p.offer(FIX)
        started = time.monotonic()
        p.step()
        assert time.monotonic() - started < 0.9  # gave up at its own timeout, not aprsd's
        assert p.view() == FixPostView(
            UNAVAILABLE, "rig fix not posted: aprsd did not answer in time"
        )

    def test_a_connection_dropped_after_the_request_is_not_a_crash(self, aprsd, clock):
        aprsd.hangup_post = True
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        assert p.view().state == UNAVAILABLE
        assert "aprsd" in p.view().text

    def test_an_unexpected_error_inside_the_post_is_contained_and_not_spoken(self, clock, logs):
        def boom(url, token, body):
            raise RuntimeError(f"boom {body['lat']} {body['lon']}")

        p = RigFixPoster(
            "http://127.0.0.1:9",
            TOKEN,
            "ic705",
            clock=clock,
            wall=clock.wall,
            post=boom,
            info=lambda *a, **k: SimpleNamespace(capabilities=frozenset({"position"})),
        )
        p.offer(FIX)
        p.step()
        assert p.view() == FixPostView(UNAVAILABLE, "rig fix not posted: aprsd client error")
        assert not any(str(LAT) in m or str(LON) in m for m in logs)
        assert any("RuntimeError" in m for m in logs)  # the type, not the message

    def test_aprsd_answering_with_junk_is_contained(self, aprsd, clock):
        def junk(url, token, body):
            raise ValueError("not json")

        p = poster(aprsd, clock, post=junk)
        p.offer(FIX)
        p.step()
        assert p.view().state == UNAVAILABLE


class TestThreadAndShutdown:
    def test_the_poll_loop_is_never_blocked_by_a_slow_aprsd(self, aprsd):
        aprsd.post_delay = 1.5
        p = RigFixPoster(aprsd.url, TOKEN, "ic705", 2.0)
        aprsd.wall = lambda: datetime.now(UTC)
        p.start()
        try:
            p.offer(FIX)
            wait_for(lambda: len(aprsd.post_headers) == 1)  # the worker is now stuck inside aprsd
            started = time.monotonic()
            for _ in range(2000):
                p.offer(FIX)  # the poll loop's whole job
            assert time.monotonic() - started < 0.5
        finally:
            aprsd.post_delay = 0.0
            p.stop(wait=2.0)  # the worker leaves aprsd's 1.5 s sleep: no thread outlives the test
            assert not p._thread.is_alive()

    def test_run_in_the_console_loop_does_not_wait_for_aprsd(self, aprsd, monkeypatch):
        aprsd.post_delay = 1.5
        aprsd.wall = lambda: datetime.now(UTC)
        p = RigFixPoster(aprsd.url, TOKEN, "ic705", 2.0)
        p.start()
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        rig = FakeRig(pos=FIX)
        try:
            app_module.run(rig, [], once=True, on_rig_fix=p.offer)
            wait_for(lambda: len(aprsd.post_headers) == 1)  # aprsd now sits on the POST
            started = time.monotonic()
            for _ in range(3):
                app_module.run(rig, [], once=True, on_rig_fix=p.offer)
            assert time.monotonic() - started < 1.0  # three polls: none waited for aprsd
        finally:
            aprsd.post_delay = 0.0
            p.stop(wait=2.0)
            assert not p._thread.is_alive()

    def test_stop_twice_and_before_start_are_safe(self, aprsd):
        p = RigFixPoster(aprsd.url, TOKEN, "ic705")
        p.stop()
        p.stop(wait=0.5)  # never started: nothing to join
        p.start()
        p.stop(wait=1.0)
        p.stop(wait=1.0)
        thread = p._thread
        assert thread is not None and not thread.is_alive()

    def test_stop_ends_the_thread_promptly_even_while_waiting_between_posts(self, aprsd):
        p = RigFixPoster(aprsd.url, TOKEN, "ic705", 15.0)
        aprsd.wall = lambda: datetime.now(UTC)
        p.start()
        p.offer(FIX)
        wait_for(lambda: len(aprsd.posts()) == 1)  # now it waits 15 s for the next cadence tick
        started = time.monotonic()
        p.stop(wait=2.0)
        assert not p._thread.is_alive()
        assert time.monotonic() - started < 1.0

    def test_nothing_is_posted_after_stop(self, aprsd, clock):
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.stop()
        p.step()
        assert aprsd.requests == []

    def test_start_twice_runs_one_thread(self, aprsd):
        p = RigFixPoster(aprsd.url, TOKEN, "ic705")
        p.start()
        first = p._thread
        p.start()
        try:
            assert p._thread is first  # the second start() did not replace or add a thread
            assert [t for t in threading.enumerate() if t is first] == [first]
        finally:
            p.stop(wait=1.0)
        assert not first.is_alive()

    def test_the_post_goes_through_the_shared_request_path(self, monkeypatch):
        calls = []

        def fake(method, url, token, path, payload=None, timeout=5.0, *, lenient=False):
            calls.append((method, path, lenient, timeout))
            return {}

        monkeypatch.setattr("rigtop.sources.aprsd_rigfix.request_json", fake)
        post_position("http://x", "t", {"lat": 1.0})
        assert calls == [("POST", "/v1/position", True, 3.0)]


class TestCoordinatesStayOutOfLogsAndText:
    SECRETS = (str(LAT), str(LON), f"{LAT:.4f}", f"{LON:.4f}", "12.5")

    def _clean(self, text: str) -> bool:
        return not any(s in text for s in self.SECRETS)

    @pytest.mark.parametrize(
        "attrs",
        [
            {},
            {"post_status": 422, "post_code": "invalid_fix"},
            {"post_status": 409, "post_code": "source_not_accepting"},
            {"post_status": 500},
            {"hangup_post": True},
            {"api_sources": set()},
            {"capabilities": ["messages"]},
        ],
        ids=["ok", "422", "409", "500", "hangup", "no-source", "old-aprsd"],
    )
    def test_no_outcome_logs_or_shows_the_coordinates(self, clock, logs, attrs):
        with FakePositionAprsd() as srv:
            srv.wall = clock.wall
            for k, v in attrs.items():
                setattr(srv, k, v)
            p = poster(srv, clock)
            p.offer(FIX)
            p.step()
            shown = [p.view().text, repr(p.view())]
        assert logs, "the scenario was expected to log something"
        assert all(self._clean(m) for m in [*logs, *shown])

    def test_a_rejected_token_and_a_dead_aprsd_show_no_coordinates_either(self, aprsd, clock, logs):
        refused = poster(aprsd, clock, token="wrong")
        refused.offer(FIX)
        refused.step()
        dead = RigFixPoster(dead_url(), TOKEN, "ic705", clock=clock, wall=clock.wall)
        dead.offer(FIX)
        dead.step()
        assert logs
        assert all(self._clean(m) for m in [*logs, refused.view().text, dead.view().text])

    def test_the_exception_text_of_an_aprsd_refusal_has_no_coordinates(self, aprsd, clock):
        aprsd.post_status = 422
        with pytest.raises(AprsdRefused) as caught:
            post_position(aprsd.url, TOKEN, {"lat": LAT, "lon": LON, "kind": "local"})
        assert self._clean(str(caught.value)) and self._clean(repr(caught.value))

    def test_the_view_type_has_no_coordinate_field(self):
        assert set(FixPostView.__dataclass_fields__) == {"state", "text"}


class TestOnlyTheRigsOwnFixIsOffered:
    """The console loop and the TUI hand the poster the rig's answer, never a fallback."""

    STATIC = Position(10.0, 20.0)
    PHONE = Position(30.0, 40.0)

    def _loop(self, monkeypatch, rig, *, fallback=None, static=None):
        seen: list = []
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        app_module.run(
            rig, [], once=True, gps_fallback=fallback, static_pos=static, on_rig_fix=seen.append
        )
        return seen

    def test_the_rig_fix_is_offered(self, monkeypatch):
        assert self._loop(monkeypatch, FakeRig(pos=FIX)) == [FIX]

    def test_a_static_position_is_never_offered(self, monkeypatch):
        seen = self._loop(monkeypatch, FakeRig(pos=None), static=self.STATIC)
        assert seen == [None]

    def test_the_gps2ip_fallback_is_never_offered(self, monkeypatch):
        fallback = SimpleNamespace(get_position=lambda: self.PHONE)
        seen = self._loop(monkeypatch, FakeRig(pos=None), fallback=fallback, static=self.STATIC)
        assert seen == [None]

    def test_no_rig_offers_nothing_but_the_absence_of_a_fix(self, monkeypatch):
        seen = self._loop(monkeypatch, None, static=self.STATIC)
        assert seen == [None]

    def test_the_rig_wins_over_the_fallback_and_only_it_is_offered(self, monkeypatch):
        fallback = SimpleNamespace(get_position=lambda: self.PHONE)
        seen = self._loop(monkeypatch, FakeRig(pos=FIX), fallback=fallback, static=self.STATIC)
        assert seen == [FIX]

    def _app(self, rig, poster_, *, fallback=None, static=None):
        return RigtopApp(
            rig=rig,
            sinks=[],
            meters=False,
            gps_fallback=fallback,
            static_pos=static,
            rig_fix_poster=poster_,
        )

    def _fallback(self):
        return SimpleNamespace(
            connected=True, get_position=lambda: self.PHONE, reconnect=lambda timeout: None
        )

    def test_the_tui_offers_the_rig_fix_and_nothing_else(self):
        seen: list = []
        poster_ = SimpleNamespace(offer=seen.append)
        self._app(FakeRig(pos=FIX), poster_)._do_poll()
        self._app(FakeRig(pos=None), poster_, fallback=self._fallback())._do_poll()
        self._app(FakeRig(pos=None), poster_, static=self.STATIC)._do_poll()
        self._app(None, poster_, static=self.STATIC)._do_poll_no_rig()
        self._app(None, poster_)._do_poll_no_rig()
        assert seen == [FIX, None, None, None, None]  # a fallback or static fix never reaches it

    def test_the_tui_rig_wins_over_a_fallback_and_only_the_rig_is_offered(self):
        seen: list = []
        poster_ = SimpleNamespace(offer=seen.append)
        res = self._app(
            FakeRig(pos=FIX), poster_, fallback=self._fallback(), static=self.STATIC
        )._do_poll()
        assert res["gps_src"] == "rig" and seen == [FIX]

    def test_picking_a_position_has_no_side_effects(self):
        """`_pick_position` only reads: nothing is offered from inside it."""
        seen: list = []
        app = self._app(FakeRig(pos=FIX), SimpleNamespace(offer=seen.append))
        assert app._pick_position(app._rig) == (FIX, "rig")
        assert app._pick_position(None) == (None, "none")
        assert seen == []

    def test_the_tui_and_the_console_use_the_same_rule(self, monkeypatch):
        """One rule for both paths: `rig_own_fix` (only a position labelled "rig")."""
        assert rig_own_fix(FIX, "rig") is FIX
        for src in ("fallback", "static", "none"):
            assert rig_own_fix(FIX, src) is None
        assert rig_own_fix(None, "rig") is None
        calls: list = []
        monkeypatch.setattr(app_module, "rig_own_fix", lambda p, s: calls.append((p, s)))
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        app_module.run(FakeRig(pos=FIX), [], once=True, on_rig_fix=lambda pos: None)
        assert calls == [(FIX, "rig")]

    def test_the_tui_without_the_option_offers_nothing(self):
        res = self._app(FakeRig(pos=FIX), None)._do_poll()
        assert res["gps_src"] == "rig"  # no poster: no error


class TestCliWiring:
    def _cfg(self, **aprsd) -> Config:
        return Config(aprsd=AprsdConfig(**aprsd) if aprsd else None)

    def test_off_by_default_builds_nothing_and_opens_nothing(self, monkeypatch):
        monkeypatch.setattr(
            cli,
            "RigFixPoster",
            lambda *a, **k: pytest.fail("no poster unless post_position is on"),
        )
        monkeypatch.setattr(
            "rigtop.sources.aprsd._urlopen",
            lambda *a, **k: pytest.fail("no network call when posting is off"),
        )
        assert cli._start_rig_fix_poster(self._cfg()) is None  # no [aprsd] at all
        assert cli._start_rig_fix_poster(self._cfg(enabled=True, token="t")) is None
        assert cli._start_rig_fix_poster(self._cfg(enabled=False, token="t")) is None
        assert [t for t in threading.enumerate() if t.name == "aprsd-rigfix"] == []

    def test_enabled_builds_and_starts_the_poster_with_the_configured_values(self, monkeypatch):
        made = []

        class Fake:
            def __init__(self, *a, **k):
                made.append((a, k))
                self.started = False

            def start(self):
                self.started = True

        monkeypatch.setattr(cli, "RigFixPoster", Fake)
        cfg = self._cfg(
            enabled=True,
            token="tok",
            url="http://127.0.0.1:9",
            post_position=True,
            post_source="radio-1",
            post_interval=7.0,
        )
        got = cli._start_rig_fix_poster(cfg)
        assert got.started
        assert made == [(("http://127.0.0.1:9", "tok", "radio-1", 7.0), {"max_fix_age": 10.0})]

    @pytest.mark.parametrize(("interval", "age"), [(2.0, 10.0), (8.0, 17.0), (60.0, MAX_FIX_AGE)])
    def test_a_slow_poll_loop_still_gets_a_usable_age_limit(self, monkeypatch, interval, age):
        made = []
        monkeypatch.setattr(
            cli,
            "RigFixPoster",
            lambda *a, **k: made.append(k) or SimpleNamespace(start=lambda: None),
        )
        cfg = self._cfg(enabled=True, token="t", post_position=True)
        cfg.interval = interval
        cli._start_rig_fix_poster(cfg)
        assert made == [{"max_fix_age": age}]

    def test_shutdown_stops_the_poster_and_survives_a_second_stop(self, aprsd):
        real = RigFixPoster(aprsd.url, TOKEN, "ic705")
        real.start()
        res = cli.AppResources(rig=None, rig_fix_poster=real)
        cli._shutdown(res)
        cli._shutdown(res)  # a second shutdown must not raise either
        assert not real._thread.is_alive()

    def test_shutdown_passes_a_bounded_wait(self):
        stopper = SimpleNamespace(stop=lambda wait=0.0: seen.append(wait))
        seen: list = []
        cli._shutdown(cli.AppResources(rig=None, rig_fix_poster=stopper))
        assert seen == [1.0]

    def test_the_console_note_carries_the_post_state_and_no_coordinates(self, clock, aprsd):
        p = poster(aprsd, clock)
        note = cli._console_note(None, p)
        assert note()[1] == ""  # waiting for a fix: say nothing
        p.offer(FIX)
        p.step()
        key, line = note()
        assert line == "posting rig fix to aprsd as ic705"
        assert str(LAT) not in line and key == ((POSTING, line))

    def test_the_console_note_is_unchanged_without_the_poster(self):
        assert cli._console_note(None, None) is None

    def test_console_note_prints_nothing_while_waiting(self):
        assert console_note(FixPostView())[1] == ""
        assert console_note(FixPostView(REFUSED, "aprsd refused: x"))[1] == "aprsd refused: x"

    def test_the_console_runs_with_the_offer_callback(self, monkeypatch):
        captured: dict = {}
        monkeypatch.setattr(cli, "run", lambda *a, **k: captured.update(k))
        poster_ = SimpleNamespace(offer=lambda pos: None, view=FixPostView)
        cli._run_console(Config(), cli.AppResources(rig=None, sinks=[], rig_fix_poster=poster_))
        assert captured["on_rig_fix"] is poster_.offer
        cli._run_console(Config(), cli.AppResources(rig=None, sinks=[]))
        assert captured["on_rig_fix"] is None


class TestConsoleReportsWhenPostingStops:
    """`--console` prints a line when the poster leaves POSTING, not only when it starts."""

    def _run(self, monkeypatch, capsys, clock, p, script, tick=5.0):
        """Poll the console loop once per script entry (a position or None), the poster stepped
        after each offer; the loop is ended by a KeyboardInterrupt on the poll after the last."""
        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)
        polls = iter(script)

        class Rig(FakeRig):
            def get_position(self):
                try:
                    return next(polls)
                except StopIteration:
                    raise KeyboardInterrupt from None

        def on_fix(pos):
            p.offer(pos)
            p.step()
            clock.advance(tick)

        app_module.run(
            Rig(), [], interval=0.1, position_note=cli._console_note(None, p), on_rig_fix=on_fix
        )
        return [ln.strip() for ln in capsys.readouterr().out.splitlines() if ln.strip()]

    def test_losing_the_fix_after_posting_is_printed(self, monkeypatch, capsys, aprsd, clock):
        p = poster(aprsd, clock)
        out = self._run(monkeypatch, capsys, clock, p, [FIX, drift(FIX, 1), None, None])
        assert out.count("posting rig fix to aprsd as ic705") == 1
        assert out.count(NO_FIX_NOTE) == 1  # said once, on the way out of POSTING
        assert out.index("posting rig fix to aprsd as ic705") < out.index(NO_FIX_NOTE)

    def test_no_fix_from_the_start_prints_nothing(self, monkeypatch, capsys, aprsd, clock):
        p = poster(aprsd, clock)
        out = self._run(monkeypatch, capsys, clock, p, [None, None, None])
        assert NO_FIX_NOTE not in out and not any("aprsd" in ln for ln in out)

    def test_a_held_position_is_printed_when_it_stops_the_posting(
        self, monkeypatch, capsys, aprsd, clock
    ):
        p = poster(aprsd, clock)
        script = [FIX] * 6  # the same position for 100 s (each poll is 20 fake seconds apart)
        out = self._run(monkeypatch, capsys, clock, p, script, tick=20.0)
        assert HELD_TEXT in out
        assert out.count(HELD_TEXT) == 1

    def test_posting_again_after_the_fix_returns_is_printed_again(
        self, monkeypatch, capsys, aprsd, clock
    ):
        p = poster(aprsd, clock)
        script = [FIX, None, None, drift(FIX, 3), drift(FIX, 4)]
        out = self._run(monkeypatch, capsys, clock, p, script)
        assert out.count("posting rig fix to aprsd as ic705") == 2
        assert out.count(NO_FIX_NOTE) == 1

    def test_console_note_says_nothing_while_waiting_unless_it_was_active(self):
        waiting = FixPostView()
        assert console_note(waiting)[1] == ""
        assert console_note(waiting, was_active=True)[1] == NO_FIX_NOTE
        assert console_note(FixPostView(HELD, HELD_TEXT))[1] == HELD_TEXT


class TestConfig:
    def test_defaults_are_off(self):
        c = AprsdConfig()
        assert (c.post_position, c.post_source, c.post_interval) == (False, "ic705", 5.0)

    def test_valid_settings(self):
        c = AprsdConfig(
            enabled=True, token="t", post_position=True, post_source="rig-1", post_interval=2
        )
        assert c.post_position and c.post_source == "rig-1" and c.post_interval == 2

    @pytest.mark.parametrize("name", ["", "IC705", "-a", "a b", "a" * 33, "a/b", "ic705\n"])
    def test_a_bad_source_name_is_refused(self, name):
        with pytest.raises(ValueError):
            AprsdConfig(enabled=True, token="t", post_source=name)

    @pytest.mark.parametrize("interval", [0, 1.99, -1, 15.1, 600])
    def test_the_interval_is_between_two_and_fifteen_seconds(self, interval):
        with pytest.raises(ValueError):
            AprsdConfig(enabled=True, token="t", post_interval=interval)

    def test_posting_needs_aprsd_enabled(self):
        with pytest.raises(ValueError, match="post_position needs enabled"):
            AprsdConfig(enabled=False, token="t", post_position=True)

    def test_the_old_position_source_name_is_an_error_not_an_alias(self, tmp_path):
        from pydantic import ValidationError

        from rigtop.config import load_config

        with pytest.raises(ValidationError, match="position_source"):
            AprsdConfig(enabled=True, token="t", position_source="ic705")
        path = tmp_path / "rigtop.toml"
        path.write_text(
            '[aprsd]\nenabled = true\ntoken = "t"\nposition_source = "ic705"\n', encoding="utf-8"
        )
        with pytest.raises((ValidationError, SystemExit)):
            load_config(path)

    def test_toml_round_trip(self, tmp_path):
        from rigtop.config import load_config

        path = tmp_path / "rigtop.toml"
        path.write_text(
            '[aprsd]\nenabled = true\ntoken = "t"\npost_position = true\n'
            'post_source = "ic705"\npost_interval = 4\n',
            encoding="utf-8",
        )
        cfg = load_config(path)
        assert cfg.aprsd.post_position and cfg.aprsd.post_interval == 4.0


class TestTuiLine:
    def _line(self, client, poster_):
        import asyncio

        async def go():
            app = RigtopApp(rig=None, sinks=[], aprsd_position=client, rig_fix_poster=poster_)
            async with app.run_test() as pilot:
                await pilot.pause(0.2)
                line = app.query_one(PositionLine)
                line.refresh_line()
                return line.render().plain

        return asyncio.run(go())

    @pytest.fixture(autouse=True)
    def _stub_workers(self, monkeypatch):
        for worker in ("_start_poll", "_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)

    def test_the_line_shows_the_post_state_under_the_gps_line(self, aprsd, clock):
        client = AprsdPosition(aprsd.url, TOKEN)
        client.poll_once()
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        text = self._line(client, p)
        first, second = text.split("\n")
        assert first.lstrip().startswith("aprsd GPS:")
        assert second.strip() == "posting rig fix to aprsd as ic705"
        assert str(LAT) not in text

    def test_a_refusal_is_shown_in_the_same_place(self, aprsd, clock):
        aprsd.api_sources = set()
        client = AprsdPosition(aprsd.url, TOKEN)
        client.poll_once()
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        assert "aprsd refused: no api-type position source named ic705" in self._line(client, p)

    def _layout(self, client, poster_):
        import asyncio

        from rigtop.sinks.tui import StationPanel

        async def go():
            app = RigtopApp(rig=None, sinks=[], aprsd_position=client, rig_fix_poster=poster_)
            async with app.run_test(size=(120, 40)) as pilot:
                await pilot.pause(0.2)
                panel = app.query_one(StationPanel)
                # the fullest the panel gets: position, zones, country, altitude, beacon
                panel.render_data(
                    Position(59.3, 18.0, alt=25.0),
                    "JO99bc",
                    "rig",
                    time.monotonic(),
                    {"cq": 14, "iaru": 18, "cc": "SE", "country": "Sweden"},
                    True,
                )
                await pilot.pause(0.1)
                line = app.query_one(PositionLine)
                return (
                    line.size.height,
                    panel.outer_size.height,
                    panel.get_content_height(panel.size, app.size, panel.size.width),
                    panel.size.height,
                    app.query_one("#top-row").size.height,
                )

        return asyncio.run(go())

    def test_the_line_is_one_row_without_a_poster_and_two_with_one(self, aprsd, clock):
        client = AprsdPosition(aprsd.url, TOKEN)
        client.poll_once()
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        line, panel, content, avail, top = self._layout(client, p)
        assert (line, top) == (PositionLine.HEIGHT_WITH_POSTER, 12) == (2, 12)
        assert panel == 12 - 2  # the station panel gets what is left of the 12-row top row
        assert avail == 8  # 10 outer rows less the border: exactly the 8 the fullest panel needs
        assert content == 8 <= avail  # every row of the fullest panel is on screen
        line, panel, content, avail, top = self._layout(client, None)
        assert (line, panel, top, avail) == (1, 11, 12, 9)
        assert content == 8 <= avail

    def test_a_long_state_line_does_not_grow_the_line(self, aprsd, clock):
        client = AprsdPosition(aprsd.url, TOKEN)
        client.poll_once()
        p = poster(aprsd, clock)
        p.offer(FIX)
        p.step()
        p._view = FixPostView(REFUSED, "aprsd refused: " + "x" * 300)
        line, panel, *_ = self._layout(client, p)
        assert (line, panel) == (2, 10)

    def test_without_the_option_the_line_is_unchanged(self, aprsd):
        client = AprsdPosition(aprsd.url, TOKEN)
        client.poll_once()
        assert "\n" not in self._line(client, None)
