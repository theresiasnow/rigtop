"""Nothing aprsd sends, or fails to send, may exit rigtop: the shared request path, the parsers
and the pollers, against hostile replies from a loopback fake."""

from __future__ import annotations

import http.client
import threading
from dataclasses import replace

import pytest
from loguru import logger

import rigtop.sources.aprsd as aprsd_module
from rigtop.sinks.position_picker import (
    console_line,
    console_update,
    picker_names,
    picker_options,
    position_line,
)
from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd import (
    MAX_BACKOFF,
    MAX_BODY,
    AprsdInbox,
    AprsdUncertain,
    backoff_delay,
    request_json,
    send_message,
)
from rigtop.sources.aprsd_position import (
    AprsdPosition,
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

BAD_STATUS = b"garbage that is not http\r\n\r\n"
TRUNCATED = b"HTTP/1.0 200 OK\r\nContent-Length: 1000\r\nContent-Type: application/json\r\n\r\n{"
DEEP = b"[" * 100_000  # fits the size cap and overflows the JSON parser's recursion limit


@pytest.fixture
def aprsd():
    with FakePositionAprsd() as srv:
        yield srv


def client(srv, **kw) -> AprsdPosition:
    return AprsdPosition(srv.url, TOKEN, **kw)


class TestPutNeverRaisesAndNeverClaimsNotChanged:
    """After the request was sent, only an answer from aprsd may say "Not changed"."""

    @pytest.mark.parametrize("raw", [BAD_STATUS, TRUNCATED], ids=["bad-status-line", "truncated"])
    def test_a_broken_reply_may_have_been_applied(self, aprsd, raw):
        aprsd.raw_put = raw
        r, status = put_selection(aprsd.url, TOKEN, {"mode": "auto"})
        assert not r.ok and status is None
        assert "may have been applied" in r.text
        assert "Not changed" not in r.text

    def test_a_connection_closed_after_the_request_may_have_been_applied(self, aprsd):
        aprsd.hangup_put = True
        r, status = put_selection(aprsd.url, TOKEN, {"mode": "auto"})
        assert not r.ok and status is None
        assert "connection lost" in r.text and "may have been applied" in r.text
        assert "Not changed" not in r.text
        assert aprsd.puts()  # the request really reached the server

    def test_a_timeout_may_have_been_applied(self, aprsd):
        aprsd.delay = 1.0
        r, _ = put_selection(aprsd.url, TOKEN, {"mode": "auto"}, timeout=0.2)
        assert not r.ok and "may have been applied" in r.text and "Not changed" not in r.text

    def test_a_200_with_a_hostile_body_counts_as_changed(self, aprsd):
        aprsd.put_raw = DEEP
        r, status = put_selection(aprsd.url, TOKEN, {"mode": "auto"})
        assert r.ok and status is None  # RecursionError in the parser stayed inside

    def test_an_oversized_200_body_counts_as_changed_and_is_not_read_whole(self, aprsd):
        aprsd.put_raw = b" " * (MAX_BODY * 4)
        r, status = put_selection(aprsd.url, TOKEN, {"mode": "auto"})
        assert r.ok and status is None

    def test_an_unexpected_error_in_the_request_path_is_contained(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("bug")

        monkeypatch.setattr(aprsd_module, "_urlopen", boom)
        r, status = put_selection("http://127.0.0.1:1", TOKEN, {"mode": "auto"})
        assert not r.ok and status is None
        assert r.text == "aprsd client error: the selection may have been applied"

    @pytest.mark.parametrize(
        "exc",
        [
            http.client.BadStatusLine("x"),
            http.client.IncompleteRead(b"ab", 10),
            http.client.LineTooLong("status line"),
            RecursionError(),
            ConnectionResetError("reset"),
            BrokenPipeError("pipe"),
        ],
        ids=lambda e: type(e).__name__,
    )
    def test_every_transport_failure_is_one_honest_line(self, monkeypatch, exc):
        def boom(*a, **k):
            raise exc

        monkeypatch.setattr(aprsd_module, "_urlopen", boom)
        r, _ = put_selection("http://127.0.0.1:1", TOKEN, {"mode": "auto"})
        assert not r.ok and "\n" not in r.text
        assert "Not changed" not in r.text or isinstance(exc, RecursionError)

    def test_a_writer_that_raises_cannot_reach_the_caller(self, aprsd):
        def broken(*a, **k):
            raise RuntimeError("bug")

        c = client(aprsd, put=broken)
        c.poll_once()
        r = c.select_auto()
        assert not r.ok and "may have been applied" in r.text


class TestSendNeverRaises:
    @pytest.mark.parametrize(
        "exc",
        [http.client.BadStatusLine("x"), http.client.IncompleteRead(b"a", 9), RecursionError()],
        ids=lambda e: type(e).__name__,
    )
    def test_a_broken_reply_may_have_been_sent(self, monkeypatch, exc):
        def boom(*a, **k):
            raise exc

        monkeypatch.setattr(aprsd_module, "_urlopen", boom)
        r = send_message("http://127.0.0.1:1", TOKEN, "W1AW", "hi")
        assert not r.ok and "may have been sent" in r.text
        assert not r.text.startswith("Not sent")


class TestPollNeverRaises:
    def test_a_broken_status_line_is_an_outage_not_a_crash(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        aprsd.raw_get = BAD_STATUS
        c.poll_once()
        assert "broken reply" in c.view().error
        assert c.view().status is not None  # the last good reading is kept

    def test_a_truncated_body_is_an_outage(self, aprsd):
        aprsd.raw_get = TRUNCATED
        c = client(aprsd)
        c.poll_once()
        assert c.view().error

    def test_a_hostile_deep_body_is_an_outage(self, aprsd):
        aprsd.get_body_bytes = DEEP
        c = client(aprsd)
        c.poll_once()
        assert c.view().error and c.view().polled

    def test_an_oversized_body_is_refused_unread(self, aprsd):
        aprsd.get_body_bytes = b'{"providers": [' + b"0," * MAX_BODY + b"0]}"
        c = client(aprsd)
        c.poll_once()
        assert "too large" in c.view().error

    def test_a_huge_integer_age_is_no_age(self, aprsd):
        aprsd.get_body_bytes = (
            b'{"selected": "tbeam", "fix_state": "fix", "age_s": 1' + b"0" * 400 + b","
            b' "providers": [{"name": "tbeam", "age_s": 1' + b"0" * 400 + b"}]}"
        )
        c = client(aprsd)
        c.poll_once()
        v = c.view()
        assert not v.error
        assert v.status.age_s is None and v.status.providers[0].age_s is None

    @pytest.mark.parametrize("value", [[1], {"a": 1}, [[]], {}])
    def test_an_unhashable_fix_state_is_no_fix(self, value):
        assert parse_position({"fix_state": value, "selected": "a"}).fix_state == "none"

    def test_poll_once_survives_a_parser_bug(self, aprsd, monkeypatch):
        import rigtop.sources.aprsd_position as mod

        monkeypatch.setattr(mod, "parse_position", lambda body: 1 // 0)
        c = client(aprsd)
        c.poll_once()
        assert "ZeroDivisionError" in c.view().error


class TestDuplicatesAndCaps:
    def test_a_repeated_provider_name_keeps_the_first(self):
        st = parse_position(
            {
                "providers": [
                    provider("a", state="fix"),
                    provider("b"),
                    provider("a", state="invalid"),
                ]
            }
        )
        assert [(p.name, p.state) for p in st.providers] == [("a", "fix"), ("b", "fix")]

    def test_a_repeated_preference_entry_keeps_the_first(self):
        st = parse_position({"selection": {"preference": ["a", "b", "a", "c", "b"]}})
        assert st.selection.preference == ("a", "b", "c")

    def test_names_that_clean_to_the_same_text_are_one(self):
        st = parse_position({"providers": [provider("a\x1b"), provider("a")]})
        assert [p.name for p in st.providers] == ["a"]

    def test_providers_and_preference_are_capped_at_32(self):
        names = [f"s{i}" for i in range(100)]
        st = parse_position(
            {"providers": [provider(n) for n in names], "selection": {"preference": names}}
        )
        assert [p.name for p in st.providers] == names[:32]
        assert st.selection.preference == tuple(names[:32])

    def test_a_provider_named_like_the_auto_row_cannot_be_confused_with_it(self):
        st = parse_position(
            {
                "providers": [provider("__auto__"), provider("auto"), provider("p0")],
                "selection": {"mode": "auto", "preference": ["__auto__", "auto", "p0"]},
            }
        )
        view = PositionView(polled=True, available=True, can_select=True, status=st)
        rows = picker_options(view)
        ids = [oid for oid, _ in rows]
        assert ids == ["auto", "p0", "p1", "p2"]
        assert len(set(ids)) == len(ids)
        assert picker_names(view) == {"p0": "__auto__", "p1": "auto", "p2": "p0"}


class TestBackoff:
    @pytest.mark.parametrize("failures", [0, 1, 5, 17, 5000, 10**6])
    def test_backoff_delay_is_finite_and_capped(self, failures):
        d = backoff_delay(3.0, failures)
        assert 3.0 <= d <= MAX_BACKOFF

    def test_backoff_doubles_then_stops(self):
        assert [backoff_delay(3.0, n) for n in (0, 1, 2, 3)] == [3.0, 6.0, 12.0, 24.0]
        assert backoff_delay(3.0, 6) == MAX_BACKOFF
        assert backoff_delay(100.0, 9) == 100.0  # an interval above the cap is not shortened

    def test_both_pollers_take_5000_failures_without_overflow(self, aprsd):
        c = client(aprsd)
        c._failures = 5000
        assert c.next_delay() == MAX_BACKOFF
        inbox = AprsdInbox(aprsd.url, TOKEN, MessageBuffer(), interval=3.0)
        inbox._failures = 5000
        inbox._stream_failures = 5000
        assert inbox.next_delay() == MAX_BACKOFF
        assert inbox._stream_delay() == MAX_BACKOFF

    def test_the_position_poller_thread_survives_many_failures(self):
        c = AprsdPosition(dead_url(), TOKEN)
        c._failures = 5000
        c.start()
        try:
            wait_for(lambda: c.view().polled)
            wait_for(lambda: c._failures == 5001)
            assert c._thread.is_alive()
        finally:
            c.stop(wait=2)
        assert not c._thread.is_alive()

    def test_the_inbox_poller_thread_survives_many_failures(self):
        buf = MessageBuffer()
        inbox = AprsdInbox(dead_url(), TOKEN, buf, interval=3.0)
        inbox._failures = 5000
        inbox.start()
        try:
            wait_for(lambda: inbox._failures == 5001)
            assert inbox._thread.is_alive()
        finally:
            inbox.stop(wait=2)
        assert not inbox._thread.is_alive()


class TestAprsdTextIsCleanedAtTheBoundary:
    def test_an_escape_laden_api_version_reaches_no_line(self, aprsd):
        aprsd.api_version = "2\x1b[31m\x07red\nnext"
        c = client(aprsd)
        c.poll_once()
        v = c.view()
        assert "is not supported" in v.error  # the incompatibility itself is still said
        for text in (v.error, v.reason, position_line(v), console_line(v), console_update(v)[1]):
            assert "\x1b" not in text and "\x07" not in text and "\n" not in text

    def test_a_reason_is_bounded(self, aprsd):
        aprsd.api_version = "9" * 5000
        c = client(aprsd)
        c.poll_once()
        assert len(c.view().error) <= 200


class TestSelectionWritesKeepCoordinatesOut:
    @staticmethod
    def _blob(seen: list[str], c: AprsdPosition) -> str:
        # Without fetched_at: a monotonic float (318.65...) can contain the digits searched for.
        view = replace(c.view(), fetched_at=None)
        return " ".join(seen) + repr(view) + position_line(c.view())

    @pytest.mark.parametrize("case", ["200", "422", "unreadable-200", "hangup", "bad-status"])
    def test_nothing_with_coordinates_is_logged_or_kept(self, aprsd, case):
        seen: list[str] = []
        # No timestamp in the captured lines, for the same reason (see conftest.logs).
        sink = logger.add(lambda m: seen.append(str(m)), level="DEBUG", format="{message}")
        try:
            c = client(aprsd)
            c.poll_once()
            if case == "422":
                aprsd.put_status = 422
            elif case == "unreadable-200":
                aprsd.put_raw = b"not json, but with 59.123456 and 18.654321 in it"
            elif case == "hangup":
                aprsd.hangup_put = True
            elif case == "bad-status":
                aprsd.raw_put = BAD_STATUS + b"59.123456"
            c.select_pinned("tbeam")
            blob = self._blob(seen, c)
        finally:
            logger.remove(sink)
        assert str(LAT) not in blob and str(LON) not in blob
        assert "59.12" not in blob and "18.65" not in blob


class TestOutageIsNotShownAsCurrent:
    def _outage(self, now_offset=600.0) -> tuple[PositionView, float]:
        st = parse_position(
            {
                "selected": "tbeam",
                "fix_state": "fix",
                "age_s": 2.0,
                "locator": "JO99bc",
                "selection": {"mode": "auto", "preference": ["tbeam"]},
                "providers": [provider("tbeam")],
            }
        )
        view = PositionView(
            polled=True,
            available=True,
            can_select=True,
            status=st,
            fetched_at=100.0,
            error="aprsd unreachable: x",
        )
        return view, 100.0 + now_offset

    def test_the_line_says_unknown_and_has_neither_a_fix_nor_a_locator(self):
        view, now = self._outage()
        line = position_line(view, now=now)
        assert line == "aprsd GPS: unknown (aprsd not answering; last: tbeam, 10m ago)"
        assert "fix" not in line and "JO99bc" not in line

    def test_a_pinned_selection_without_a_fix_is_also_unknown(self):
        view, now = self._outage()
        st = parse_position(
            {"selection": {"mode": "pinned", "pinned": "lilygo"}, "fix_state": "none"}
        )
        view = PositionView(**{**view.__dict__, "status": st})
        line = position_line(view, now=now)
        assert line.startswith("aprsd GPS: unknown (aprsd not answering; last: no position")
        assert "pinned" not in line and "no fix" not in line

    def test_the_picker_rows_do_not_show_old_data_as_live(self):
        view, now = self._outage()
        row = dict(picker_options(view, now=now))["p0"]
        assert "unknown" in row and "active" not in row and "fix " not in row.replace("fixed", "")
        assert "?" in row

    def test_provider_ages_keep_counting_while_polling_is_quiet(self):
        view, _ = self._outage()
        view = PositionView(**{**view.__dict__, "error": ""})
        assert dict(picker_options(view, now=100.0))["p0"].rstrip().endswith("1s")
        assert dict(picker_options(view, now=110.0))["p0"].rstrip().endswith("11s")
        assert dict(picker_options(view, now=100.0 + 600))["p0"].rstrip().endswith("10m")


class TestConsoleKeyIgnoresAge:
    def _view(self, **sel) -> PositionView:
        st = parse_position(
            {
                "selected": "tbeam",
                "fix_state": "fix",
                "age_s": 1.0,
                "locator": "JO99bc",
                "selection": {"mode": "auto", "preference": ["tbeam"], **sel},
                "providers": [provider("tbeam")],
            }
        )
        return PositionView(polled=True, available=True, can_select=True, status=st, fetched_at=0)

    def test_getting_older_does_not_change_the_key(self):
        view = self._view()
        k1, line1 = console_update(view, now=1.0)
        k2, line2 = console_update(view, now=500.0)
        assert k1 == k2 and line1 != line2

    @pytest.mark.parametrize(
        "change",
        [
            {"mode": "pinned", "pinned": "tbeam"},
            {"note": "saved choice not restored"},
        ],
    )
    def test_a_real_change_changes_the_key(self, change):
        assert console_update(self._view())[0] != console_update(self._view(**change))[0]

    def test_an_outage_changes_the_key(self):
        view = self._view()
        down = PositionView(**{**view.__dict__, "error": "x"})
        assert console_update(view)[0] != console_update(down)[0]


class TestPollerLifecycle:
    def test_start_polls_and_stop_ends_the_thread(self, aprsd):
        c = client(aprsd)
        c.start()
        try:
            wait_for(lambda: c.view().polled)
            assert c.view().status.selected == "tbeam"
            assert c._thread.name == "aprsd-position" and c._thread.is_alive()
        finally:
            c.stop(wait=2)
        assert not c._thread.is_alive()

    def test_stop_cuts_the_backoff_wait_short_when_aprsd_is_down(self):
        c = AprsdPosition(dead_url(), TOKEN)
        c._failures = 30  # next wait: the 60 s cap
        c.start()
        try:
            wait_for(lambda: c.view().polled)
            assert c.next_delay() == MAX_BACKOFF
        finally:
            c.stop(wait=2)  # returns long before 60 s only if stop wakes the wait
        assert not c._thread.is_alive()

    def test_stop_before_start_is_harmless(self, aprsd):
        client(aprsd).stop(wait=1)


class TestRefreshIsTheAnythingElseThreadsJob:
    def test_a_refused_put_asks_the_poller_thread_and_never_polls_inline(self, aprsd, monkeypatch):
        c = client(aprsd)
        c.poll_once()
        polled_on: list[str] = []
        real = c.poll_once

        def spy():
            polled_on.append(threading.current_thread().name)
            real()

        monkeypatch.setattr(c, "poll_once", spy)
        aprsd.put_status = 422
        caller = threading.current_thread().name
        c.select_auto()  # no poller thread running: nobody polls, a refresh is pending
        assert polled_on == []
        assert c._wake.is_set()
        c.start()
        try:
            wait_for(lambda: polled_on)
        finally:
            c.stop(wait=2)
        assert set(polled_on) == {"aprsd-position"} and caller not in polled_on

    def test_a_timeout_triggers_a_get_after_the_put(self, aprsd):
        aprsd.delay = 0.6
        c = client(aprsd, put=lambda url, tok, payload: put_selection(url, tok, payload, 0.2))
        c.poll_once()
        c.start()
        try:
            wait_for(lambda: c._failures == 0 and c.view().polled)
            aprsd.requests.clear()
            r = c.select_auto()
            assert not r.ok and "may have been applied" in r.text

            def get_after_put() -> bool:
                kinds = [m for m, p, _ in aprsd.requests if p != "/v1"]
                return "PUT" in kinds and "GET" in kinds[kinds.index("PUT") :]

            wait_for(get_after_put)
        finally:
            c.stop(wait=2)

    def test_a_refused_put_then_reads_the_state_aprsd_really_has(self, aprsd):
        c = client(aprsd)
        c.poll_once()
        c.start()
        try:
            aprsd.put_status = 503
            aprsd.apply({"mode": "pinned", "source": "lilygo"})  # moved behind our back
            c.select_auto()
            wait_for(lambda: c.view().status.selection.pinned == "lilygo")
        finally:
            c.stop(wait=2)


def test_request_json_raises_only_its_own_errors(aprsd):
    aprsd.raw_get = BAD_STATUS
    with pytest.raises(AprsdUncertain, match="broken reply"):
        request_json("GET", aprsd.url, TOKEN, "/v1/position")
