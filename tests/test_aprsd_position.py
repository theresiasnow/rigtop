"""aprsd own-position client: polling, selection writes, failure isolation, rendering."""

from __future__ import annotations

import functools
import threading

import pytest
from loguru import logger

from rigtop.sinks.position_picker import (
    console_line,
    console_update,
    format_age,
    moved,
    picker_names,
    picker_options,
    position_line,
    unavailable_reason,
)
from rigtop.sources.aprsd_position import (
    MIN_INTERVAL,
    AprsdPosition,
    PositionStatus,
    PositionView,
    parse_position,
    put_selection,
)
from tests.fake_aprsd_position import (
    LAT,
    LON,
    TOKEN,
    FakePositionAprsd,
    dead_url,
    provider,
    wait_for,
)


@pytest.fixture
def aprsd():
    with FakePositionAprsd() as srv:
        yield srv


def client(srv, token=TOKEN, **kw) -> AprsdPosition:
    return AprsdPosition(srv.url, token, **kw)


class TestPolling:
    def test_reads_the_selection_and_providers(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        v = c.view()
        assert v.available and v.can_select and not v.error
        assert v.status.selected == "tbeam"
        assert v.status.fix_state == "fix"
        assert v.status.locator == "JO99bc"
        assert [p.name for p in v.status.providers] == ["tbeam", "lilygo", "fixed"]
        assert v.status.providers[1].state == "stale"
        assert v.status.selection.mode == "auto"

    def test_unknown_extra_fields_are_ignored(self, aprsd):
        aprsd.extra_fields = {"accuracy_m": 3, "x": [1, 2], "providers_extra": {}}
        aprsd.providers[0]["new_thing"] = "?"
        c = client(aprsd)
        c.poll_once()
        assert c.view().status.selected == "tbeam"

    def test_old_aprsd_without_position_is_unavailable_and_never_asked(self, aprsd):
        aprsd.capabilities = ["messages", "routes", "events"]
        c = client(aprsd)
        c.poll_once()
        v = c.view()
        assert v.polled and not v.available and not v.can_select and not v.error
        assert "position" in v.reason
        assert ("GET", "/v1/position", {}) not in aprsd.requests  # capability gates the poll
        assert unavailable_reason(c).startswith("GPS source: aprsd has no position capability")

    def test_unavailable_state_rechecks_slowly_and_picks_up_an_upgrade(self, aprsd):
        aprsd.capabilities = ["messages"]
        c = client(aprsd, interval=3.0)
        c.poll_once()
        assert c.next_delay() >= 60  # slow re-check, not an outage
        aprsd.capabilities = ["messages", "position", "position_selection"]
        c.poll_once()  # the next re-check re-reads GET /v1
        assert c.view().available and c.view().can_select

    def test_position_without_selection_shows_but_cannot_pick(self, aprsd):
        aprsd.capabilities = ["messages", "position"]
        c = client(aprsd)
        c.poll_once()
        v = c.view()
        assert v.available and not v.can_select
        assert position_line(v).startswith("aprsd GPS: tbeam")
        assert unavailable_reason(c) == (
            "GPS source: this aprsd version cannot switch sources (upgrade aprsd)"
        )
        assert "no named position sources" not in unavailable_reason(c)
        assert c.select_pinned("tbeam").ok is False
        assert aprsd.puts() == []  # not even attempted

    def test_works_without_the_messages_capability(self, aprsd):
        aprsd.capabilities = ["position", "position_selection"]
        c = client(aprsd)
        c.poll_once()
        assert c.view().available

    def test_interval_never_below_two_seconds(self):
        assert AprsdPosition("http://x", "t", interval=1.0)._interval == MIN_INTERVAL
        assert AprsdPosition("http://x", "t", interval=7.0)._interval == 7.0

    def test_aprsd_down_keeps_last_reading_marked_stale_and_backs_off(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        assert not c.view().error
        aprsd.position_status = 503
        c.poll_once()
        v = c.view()
        assert v.error and v.status is not None and v.status.selected == "tbeam"
        assert "not answering" in position_line(v)
        assert c.next_delay() == 6.0
        c.poll_once()
        assert c.next_delay() == 12.0

    def test_down_from_the_start_is_not_fatal(self):
        c = AprsdPosition(dead_url(), TOKEN)
        c.poll_once()
        v = c.view()
        assert v.polled and v.status is None and v.error
        assert "unreachable" in unavailable_reason(c)
        assert position_line(v).startswith("aprsd GPS: unavailable")

    def test_recovers_after_an_outage(self, aprsd):
        c = client(aprsd)
        aprsd.position_status = 503
        c.poll_once()
        assert c.view().error
        aprsd.position_status = 200
        c.poll_once()
        assert not c.view().error and c.view().status.selected == "tbeam"
        assert c.next_delay() == 3.0

    def test_bad_token_says_so(self, aprsd):
        c = client(aprsd, token="wrong")
        c.poll_once()
        assert "rejected the token" in c.view().error

    def test_server_error_and_garbage_are_isolated(self, aprsd):
        c = client(aprsd)
        aprsd.position_status = 500
        c.poll_once()
        assert "500" in c.view().error
        aprsd.position_status = 200
        aprsd.position_body = ["not", "an", "object"]
        c.poll_once()
        assert c.view().error
        aprsd.position_body = {"fix_state": "teleported", "providers": "nope", "age_s": "x"}
        c.poll_once()
        v = c.view()
        assert not v.error and v.status.fix_state == "none" and v.status.providers == ()

    def test_poll_never_raises_on_an_unexpected_exception(self, aprsd, monkeypatch):
        c = client(aprsd)
        monkeypatch.setattr(
            "rigtop.sources.aprsd_position.fetch_position",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        c.poll_once()
        assert "RuntimeError" in c.view().error

    def test_hostile_text_is_stripped(self, aprsd):
        aprsd.providers[0]["name"] = "tb\x1b[31meam\n" + "x" * 200
        aprsd.providers[0]["detail"] = "a\x00b"
        c = client(aprsd)
        c.poll_once()
        p = next(p for p in c.view().status.providers if p.name.startswith("tb"))
        assert "\x1b" not in p.name and "\n" not in p.name and len(p.name) <= 64
        assert p.detail == "ab"

    def test_a_bad_locator_is_dropped(self):
        st = parse_position({"selected": "a", "fix_state": "fix", "locator": "<script>"})
        assert st.locator is None


class TestCoordinatesStayOut:
    def test_status_has_no_coordinate_fields(self):
        names = set(PositionStatus.__dataclass_fields__)
        assert not names & {"lat", "lon", "alt", "latitude", "longitude"}

    def test_never_logged_or_kept_even_when_polls_fail_and_succeed(self, aprsd):
        seen: list[str] = []
        sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG")
        try:
            c = client(aprsd)
            c.poll_once()
            aprsd.position_status = 500
            c.poll_once()
            c._token = "wrong"
            c.poll_once()
        finally:
            logger.remove(sink)
        blob = " ".join(seen) + repr(c.view()) + position_line(c.view())
        assert str(LAT) not in blob and str(LON) not in blob
        assert "59.12" not in blob and "18.65" not in blob

    def test_the_view_text_never_contains_the_coordinates(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        text = position_line(c.view()) + " ".join(label for _, label in picker_options(c.view()))
        assert "59." not in text and "18.6" not in text


class TestSelectionWrites:
    def test_pin_a_source(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        r = c.select_pinned("lilygo")
        assert r.ok
        assert aprsd.puts() == [{"mode": "pinned", "source": "lilygo"}]
        v = c.view()  # the PUT response replaces the view at once
        assert v.status.selection.mode == "pinned" and v.status.selection.pinned == "lilygo"
        assert v.status.selected is None  # stale source: no silent fallback, no position

    def test_auto_and_preference(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        assert c.select_pinned("lilygo").ok
        assert c.select_auto().ok
        assert c.select_auto(["fixed", "tbeam", "lilygo"]).ok
        assert aprsd.puts() == [
            {"mode": "pinned", "source": "lilygo"},
            {"mode": "auto"},
            {"mode": "auto", "preference": ["fixed", "tbeam", "lilygo"]},
        ]
        assert c.view().status.selection.preference == ("fixed", "tbeam", "lilygo")
        assert c.view().status.selected == "fixed"

    def test_422_shows_the_aprsd_text(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        r = c.select_pinned("nope")
        assert not r.ok and r.text == "Not changed: invalid_request: source is an unknown source"

    def test_409_no_sources(self, aprsd):
        aprsd.put_status, aprsd.put_code = 409, "no_position_sources"
        aprsd.put_message = "no position sources are configured"
        c = client(aprsd)
        c.poll_once()
        r = c.select_auto()
        assert not r.ok
        assert r.text == "Not changed: no_position_sources: no position sources are configured"

    def test_401(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        c._token = "wrong"
        r = c.select_auto()
        assert not r.ok and "rejected the token" in r.text

    @pytest.mark.parametrize("body", [b"", b"{}"])
    def test_an_aprsd_without_the_route_answers_404_and_the_text_falls_back(self, aprsd, body):
        aprsd.selection_route = False  # an aprsd that predates PUT /v1/position/selection
        c = client(aprsd)
        c.poll_once()
        assert c.select_auto().text == "Not changed: HTTP 404"

    def test_failed_put_leaves_the_view_alone(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        before = c.view().status
        aprsd.put_status = 422
        c.select_pinned("tbeam")
        assert c.view().status == before  # nothing changed, and nothing invented
        assert c.view().error == ""

    def test_503_storage_unavailable_shows_aprsd_text_and_the_state_is_refetched(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        c.start()  # the poller thread does the re-read, nobody else touches poll state
        try:
            aprsd.put_status, aprsd.put_code = 503, "storage_unavailable"
            aprsd.put_message = "the selection could not be saved; nothing changed"
            # aprsd's state moves on behind our back (another client): the view must follow GET,
            # not whatever we assumed before the failed PUT.
            aprsd.apply({"mode": "pinned", "source": "lilygo"})
            r = c.select_auto()
            assert not r.ok
            assert r.text == (
                "Not changed: storage_unavailable: the selection could not be saved; "
                "nothing changed"
            )
            wait_for(lambda: c.view().status.selection.pinned == "lilygo")  # 3 s poll: forced
        finally:
            c.stop(wait=2)

    def test_timeout_says_it_may_have_been_applied(self, aprsd):
        aprsd.delay = 1.0
        c = client(aprsd, put=functools.partial(put_selection, timeout=0.3))
        c.poll_once()
        r = c.select_auto()
        assert not r.ok and "may have been applied" in r.text

    def test_connection_refused(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        c._url = dead_url()
        r = c.select_auto()
        assert not r.ok and r.text.startswith("Not changed: aprsd unreachable")

    @pytest.mark.parametrize("raw", [b"not json{", b'"a string"', b"[1]"])
    def test_a_200_with_an_unusable_body_still_counts_as_changed(self, aprsd, raw):
        aprsd.put_raw = raw
        r, status = put_selection(aprsd.url, TOKEN, {"mode": "auto"})
        assert r.ok and status is None

    def test_a_poll_that_began_before_the_put_cannot_overwrite_it(self, aprsd, monkeypatch):
        import rigtop.sources.aprsd_position as mod

        c = client(aprsd)
        c.poll_once()
        started, release = threading.Event(), threading.Event()
        real = mod.fetch_position

        def slow(*a, **k):
            reading = real(*a, **k)  # read before the selection changes...
            started.set()
            release.wait(5)
            return reading  # ...delivered after it

        monkeypatch.setattr(mod, "fetch_position", slow)
        t = threading.Thread(target=c.poll_once)
        t.start()
        assert started.wait(5)
        assert c.select_pinned("lilygo").ok  # lands while the older poll is in flight
        release.set()
        t.join(5)
        assert c.view().status.selection.mode == "pinned"


class TestRendering:
    def _view(self, **kw) -> PositionView:
        body = {
            "selected": "tbeam",
            "fix_state": "fix",
            "age_s": 3.0,
            "locator": "JO99bc",
            "selection": {"mode": "auto", "pinned": None, "preference": ["tbeam", "lilygo"]},
            "providers": [provider("tbeam"), provider("lilygo", state="disconnected", age_s=None)],
        }
        body.update(kw)
        return PositionView(
            polled=True, available=True, can_select=True, status=parse_position(body),
            fetched_at=100.0,
        )  # fmt: skip

    def test_active_source_line(self):
        assert position_line(self._view(), now=100.0) == "aprsd GPS: tbeam · fix · 3s · JO99bc"

    def test_age_keeps_counting_between_polls(self):
        assert "· 13s ·" in position_line(self._view(), now=110.0)

    def test_static_fix(self):
        v = self._view(selected="fixed", fix_state="static", age_s=None, locator="JO99bc")
        assert position_line(v, now=100.0) == "aprsd GPS: fixed · fixed · JO99bc"
        assert "?" not in position_line(v, now=100.0)

    def test_static_provider_in_the_list_says_fixed_not_a_question_mark(self):
        v = self._view(
            providers=[provider("tbeam"), provider("home", "static", age_s=None)],
            selection={"mode": "auto", "pinned": None, "preference": ["tbeam", "home"]},
        )
        rows = dict(picker_options(v, now=100.0))
        assert rows["p1"].rstrip().endswith("fixed") and "?" not in rows["p1"]  # home
        assert rows["p0"].rstrip().endswith("1s")  # a stream source still shows its age

    def test_a_streaming_provider_without_an_age_stays_a_question_mark(self):
        v = self._view(providers=[provider("lilygo", state="waiting", age_s=None)])
        assert dict(picker_options(v, now=100.0))["p0"].rstrip().endswith("?")

    def test_the_note_is_parsed_and_tolerated_when_absent(self):
        note = "pinned source 'x' no longer configured; reverted to auto"
        sel = {"mode": "auto", "pinned": None, "preference": ["tbeam"], "note": note}
        assert parse_position({"selection": sel}).selection.note == note
        sel.pop("note")
        assert parse_position({"selection": sel}).selection.note is None
        assert parse_position({"selection": {**sel, "note": 5}}).selection.note is None
        assert parse_position({"selection": {**sel, "note": None}}).selection.note is None

    def test_console_line_carries_the_note_so_a_change_prints_again(self):
        note = "pinned source 'x' no longer configured; reverted to auto"
        sel = {"mode": "auto", "pinned": None, "preference": ["tbeam"], "note": note}
        line = console_line(self._view(selection=sel), now=100.0)
        assert line == f"aprsd GPS: tbeam · fix · 3s · JO99bc · aprsd: {note}"
        assert console_line(self._view(), now=100.0) == "aprsd GPS: tbeam · fix · 3s · JO99bc"
        assert console_line(PositionView()) == ""

    def test_no_position(self):
        v = self._view(selected=None, fix_state="none", age_s=None, locator=None)
        assert position_line(v, now=100.0) == "aprsd GPS: no position"

    def test_pinned_without_fix_is_said_plainly(self):
        v = self._view(
            selected=None,
            fix_state="none",
            age_s=None,
            locator=None,
            selection={"mode": "pinned", "pinned": "lilygo", "preference": []},
        )
        assert position_line(v, now=100.0) == "aprsd GPS: pinned: lilygo, no fix"

    def test_pinned_with_fix_is_marked(self):
        v = self._view(selection={"mode": "pinned", "pinned": "tbeam", "preference": []})
        assert position_line(v, now=100.0).startswith("aprsd GPS: tbeam (pinned) · fix")

    def test_outage_marker_with_age(self):
        v = self._view()
        v = PositionView(**{**v.__dict__, "error": "aprsd unreachable: x"})
        line = position_line(v, now=145.0)
        assert line == "aprsd GPS: unknown (aprsd not answering; last: tbeam, 45s ago)"

    def test_nothing_before_the_first_poll(self):
        assert position_line(PositionView()) == ""

    def test_format_age(self):
        assert [format_age(x) for x in (None, 0, 59.9, 119, 120, 7199, 7200)] == [
            "?", "0s", "59s", "119s", "2m", "119m", "2h",
        ]  # fmt: skip

    def test_picker_lists_auto_then_every_provider_in_preference_order(self):
        rows = picker_options(self._view())
        assert [oid for oid, _ in rows] == ["auto", "p0", "p1"]
        assert list(picker_names(self._view()).values()) == ["tbeam", "lilygo"]
        assert rows[0][1].startswith("● Auto")
        assert "active" in rows[1][1] and "nmea-tcp" in rows[1][1] and "fix" in rows[1][1]
        assert "disconnected" in rows[2][1]

    def test_picker_marks_the_pinned_source_not_auto(self):
        v = self._view(selection={"mode": "pinned", "pinned": "lilygo", "preference": []})
        rows = dict(picker_options(v))
        assert rows["auto"].startswith("  ")
        assert "pinned" in rows["p1"] and "pinned" not in rows["p0"]  # lilygo, tbeam

    def test_moved(self):
        assert moved(["a", "b", "c"], "b", -1) == ["b", "a", "c"]
        assert moved(["a", "b", "c"], "a", -1) is None
        assert moved(["a", "b", "c"], "c", 1) is None
        assert moved(["a", "b", "c"], "x", 1) is None


class TestUnavailableReasons:
    def test_no_aprsd_configured(self):
        assert "enable [aprsd]" in unavailable_reason(None)

    def test_before_the_first_poll(self):
        assert "waiting" in unavailable_reason(AprsdPosition("http://x", "t"))

    def test_nothing_to_explain_when_selectable(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        assert unavailable_reason(c) == ""


class TestConsoleMode:
    def _run(self, monkeypatch, note):
        import rigtop.app as app_module
        from rigtop.sources import Position

        monkeypatch.setattr(app_module, "_key_listener", lambda stop, tui_sink=None: None)

        class Sink:
            tui = False

            def send(self, pos, grid, **extras):
                return None

            def __str__(self):
                return "Sink"

        app_module.run(
            None, [Sink()], once=True, static_pos=Position(lat=LAT, lon=LON), position_note=note
        )

    def test_prints_the_active_source_line_without_coordinates(self, aprsd, monkeypatch, capsys):
        c = client(aprsd)
        c.poll_once()
        self._run(monkeypatch, lambda: console_update(c.view()))
        out = capsys.readouterr().out
        assert "  aprsd GPS: tbeam · fix" in out
        (line,) = [ln for ln in out.splitlines() if "aprsd GPS" in ln]
        assert str(LAT) not in line and str(LON) not in line  # the line itself: no coordinates

    def test_prints_nothing_before_the_first_poll(self, monkeypatch, capsys):
        c = AprsdPosition("http://x", "t")
        self._run(monkeypatch, lambda: console_update(c.view()))
        assert "aprsd GPS" not in capsys.readouterr().out
