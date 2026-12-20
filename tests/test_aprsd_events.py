"""The aprsd inbox with the event stream: snapshot, resume, resync, fallback, reconnect, stop.

Runs against tests/fake_aprsd.py (loopback, no real aprsd, no RF).
"""

from __future__ import annotations

import itertools
import threading
import time

import pytest

import rigtop.sources.aprsd as aprsd_module
from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd import AprsdInbox
from tests.fake_aprsd import END, TOKEN, FakeAprsd, ev, msg


class RecBuf(MessageBuffer):
    """Records every set_status call, so a short-lived status cannot be missed by sampling."""

    def __init__(self):
        super().__init__()
        self.statuses: list[tuple[str, float | None]] = []

    def set_status(self, status, last_ok=None):
        self.statuses.append((status, last_ok))
        super().set_status(status, last_ok)

    def error_statuses(self) -> list[str]:
        return [s for s, _ in self.statuses if s]


@pytest.fixture
def server():
    s = FakeAprsd()
    yield s
    s.close()


def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _lines(b: MessageBuffer) -> list[str]:
    return [line for _d, _c, line in b._msgs]


def _text(b: MessageBuffer) -> str:
    return "\n".join(_lines(b))


@pytest.fixture
def running(server):
    started: list[AprsdInbox] = []

    def go(**kw):
        b = RecBuf()
        inbox = AprsdInbox(server.url, TOKEN, b, interval=kw.pop("interval", 0.05), **kw)
        inbox.start()
        started.append(inbox)
        return inbox, b

    yield go
    for i in started:
        i.stop(wait=3)
        assert i._thread is not None and not i._thread.is_alive()  # nothing leaks between tests


@pytest.fixture
def unstable_is_stable(monkeypatch):
    """Treat any stream that dropped as having been healthy (so it shows the stale marker)."""
    monkeypatch.setattr(aprsd_module, "_STREAM_STABLE", 0.0)


class TestSnapshotThenStream:
    def test_new_and_updated_messages_arrive_without_polling(self, server, running):
        server.messages = [msg("1", rev=4, text="old")]
        _inbox, b = running(interval=60.0)  # a poll interval this long proves it is the stream
        box = server.next_stream()
        assert _until(lambda: "old" in _text(b))
        box.put(ev(5, "message.created", msg("2", rev=5, text="fresh")))
        assert _until(lambda: "fresh" in _text(b))
        box.put(ev(6, "message.updated", msg("2", rev=6, state="received", text="fresh2")))
        assert _until(lambda: "fresh2" in _text(b))
        assert len(b._msgs) == 2  # the update replaced the message, it did not add a copy
        assert server.paths().count("/v1/messages") == 1  # one snapshot, never re-polled

    def test_stream_resumes_from_the_highest_rev_in_the_snapshot(self, server, running):
        server.messages = [msg("2", rev=9), msg("1", rev=4)]
        running(interval=60.0)
        server.next_stream()
        assert server.event_requests()[0]["Last-Event-ID"] == "9"

    def test_empty_snapshot_resumes_from_zero_so_nothing_is_missed(self, server, running):
        running(interval=60.0)
        server.next_stream()
        assert server.event_requests()[0]["Last-Event-ID"] == "0"

    def test_token_and_accept_header_are_sent(self, server, running):
        running(interval=60.0)
        server.next_stream()
        h = server.event_requests()[0]
        assert h["Authorization"] == f"Bearer {TOKEN}"
        assert h["Accept"] == "text/event-stream"

    def test_polling_is_used_when_the_events_capability_is_absent(self, server, running):
        server.capabilities = ["messages", "routes"]
        server.messages = [msg("1", text="polled")]
        running(interval=0.05)
        assert _until(lambda: server.paths().count("/v1/messages") >= 3)
        assert "/v1/events" not in server.paths()

    def test_the_real_servers_preamble_is_handled(self, server, running):
        # aprsd writes `retry: 3000` and `: connected` straight after the headers.
        server.preamble = True
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "message.created", msg("1", rev=1, text="after-preamble")))
        assert _until(lambda: "after-preamble" in _text(b))
        assert inbox._retry_hint == 3.0


class TestEventHandling:
    def test_unknown_events_and_route_changes_are_ignored(self, server, running):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "route.changed", {"route": "rf", "connected": True}))
        box.put(ev(2, "something.new", msg("ghost", rev=2, text="not-a-message-event")))
        box.put(ev(3, "message.created", msg("1", rev=3, text="after")))
        assert _until(lambda: "after" in _text(b))
        assert len(b._msgs) == 1  # the unknown event's message-shaped payload was not added
        assert "not-a-message-event" not in _text(b)

    def test_malformed_event_data_is_skipped_not_fatal(self, server, running):
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "message.created", "{not json"))
        box.put(ev(2, "message.created", "[1, 2]"))
        box.put(ev(3, "message.created", {"no": "id"}))
        box.put(ev(4, "message.created", msg("1", rev=4, text="survived")))
        assert _until(lambda: "survived" in _text(b))
        assert inbox._thread is not None and inbox._thread.is_alive()

    def test_keepalive_comments_and_retry_lines_are_ignored(self, server, running):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(": keepalive\n\n")
        box.put("retry: 3000\n\n")
        box.put(ev(1, "message.created", msg("1", rev=1, text="ok")))
        assert _until(lambda: "ok" in _text(b))

    def test_a_keepalive_counts_as_contact(self, server, running):
        inbox, _b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: inbox._last_ok is not None)
        before = inbox._last_ok
        time.sleep(0.05)
        box.put(": keepalive\n\n")
        assert _until(lambda: inbox._last_ok > before)

    def test_an_update_for_a_message_the_snapshot_did_not_have_is_added(self, server, running):
        server.messages = [msg("9", rev=9, created="2026-12-19T19:00:00Z", text="newer")]
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        old = msg("3", rev=10, created="2026-12-19T10:00:00Z", text="old")
        box.put(ev(10, "message.updated", old))
        assert _until(lambda: len(b._msgs) == 2)
        assert "old" in _lines(b)[0] and "newer" in _lines(b)[1]  # oldest first

    def test_only_the_newest_messages_are_kept_on_screen_and_in_memory(self, server, running):
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        for n in range(1, 61):
            created = f"2026-12-19T18:{n // 60:02d}:{n % 60:02d}Z"
            m = msg(f"m{n:02d}", rev=n, created=created, text=f"t{n}")
            box.put(ev(n, "message.created", m))
        assert _until(lambda: len(b._msgs) == 50 and "t60" in _lines(b)[-1])
        assert "t10" not in _text(b) and "t11" in _lines(b)[0]
        assert len(inbox._msgs) == 50  # bounded: a long-lived stream cannot grow without limit

    def test_a_replayed_older_state_does_not_replace_a_newer_one(self, server, running):
        # The snapshot already holds X as acked (rev 25); the resumed stream replays rev 20.
        server.messages = [msg("x", direction="out", state="acked", rev=25, text="hello")]
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: "✓" in _text(b))
        stale = msg("x", direction="out", state="sent", rev=20, text="hello")
        box.put(ev(20, "message.updated", stale))
        box.put(ev(26, "message.created", msg("y", rev=26, text="marker")))
        assert _until(lambda: "marker" in _text(b))  # the replay was processed before this
        assert "✓" in _text(b)  # and did not undo the ack

    def test_an_event_with_no_rev_is_still_applied(self, server, running):
        server.messages = [msg("x", rev=25, text="before")]
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        bare = msg("x", text="after")
        del bare["rev"]
        box.put(ev(26, "message.updated", bare))
        assert _until(lambda: "after" in _text(b))


class TestResync:
    def test_resync_lists_again_and_adopts_the_servers_id(self, server, running):
        server.messages = [msg("1", rev=500, text="before")]
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: "before" in _text(b))
        # The server restarted with fewer events than our id: it names its own latest id.
        server.messages = [msg("1", rev=3, text="before"), msg("2", rev=3, text="missed")]
        box.put(ev(3, "resync", {"reason": "history_truncated"}))
        assert _until(lambda: "missed" in _text(b))
        assert inbox._last_id == 3  # lower than before, because the server said so
        assert server.paths().count("/v1/messages") == 2
        box.put(ev(4, "message.created", msg("3", rev=4, text="carry-on")))
        assert _until(lambda: "carry-on" in _text(b))  # the same stream carries on

    def test_resync_without_a_usable_id_falls_back_to_the_snapshot_revs(self, server, running):
        server.messages = [msg("1", rev=7, text="a")]
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: "a" in _text(b))
        server.messages = [msg("1", rev=12, text="a"), msg("2", rev=12, text="b")]
        box.put(ev(None, "resync", {"reason": "history_truncated"}))
        assert _until(lambda: "b" in _text(b))
        assert inbox._last_id == 12

    @pytest.mark.parametrize("bad_id", ["²", "٣", "-1", "1.5"])
    def test_a_hostile_event_id_does_not_kill_the_stream(self, server, running, bad_id):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        data = '{"id": "1", "rev": 1, "text": "ok", "created": "2026-12-19T18:40:00Z"}'
        box.put(f"id: {bad_id}\nevent: message.created\ndata: {data}\n\n")
        box.put(ev(2, "message.created", msg("2", rev=2, text="still-here")))
        assert _until(lambda: "still-here" in _text(b))

    def test_a_failing_re_list_keeps_the_old_rows_and_resumes_from_the_old_id(
        self, server, running
    ):
        server.messages = [msg("1", rev=5, text="kept")]
        inbox, b = running(interval=0.05)
        box = server.next_stream()
        assert _until(lambda: "kept" in _text(b))
        server.messages_status = 500
        box.put(ev(99, "resync", {"reason": "history_truncated"}))
        assert _until(lambda: inbox._stream_failures >= 1 or inbox._failures >= 1)
        assert "kept" in _text(b)  # the last good data stays on screen
        assert inbox._last_id == 5  # not advanced to the resync id: that listing never arrived
        server.messages_status = 200
        server.next_stream(timeout=8)  # the client comes back on its own
        assert server.event_requests()[-1]["Last-Event-ID"] == "5"

    def test_resync_storms_are_cut_off(self, server, running):
        server.messages = [msg("1", rev=1, text="x")]
        inbox, _b = running(interval=0.05)
        box = server.next_stream()
        for n in (2, 3, 4):
            box.put(ev(n, "resync", {"reason": "history_truncated"}))
        assert _until(lambda: inbox._stream_failures >= 1)  # the second one ended the stream
        assert server.paths().count("/v1/messages") <= 3  # not one snapshot per event


class TestStreamFallback:
    """A stream that cannot be kept up must not stop the inbox: it polls and retries later."""

    @pytest.mark.parametrize("status", [503, 404, 401])
    def test_a_refused_stream_leaves_polling_in_charge_with_fresh_data(
        self, server, running, status
    ):
        server.events_status = status
        server.messages = [msg("1", text="polled")]
        _inbox, b = running(interval=0.05)
        assert _until(lambda: server.paths().count("/v1/messages") >= 5)
        assert "polled" in _text(b)
        assert b.error_statuses() == []  # snapshots succeed: nothing is stale or failing

    def test_stream_retries_back_off_and_the_gate_is_re_read(self, server, running):
        server.events_status = 503
        inbox, _b = running(interval=0.05)
        assert _until(lambda: inbox._stream_failures >= 4, timeout=8)
        times = server.event_request_times()
        gaps = [b - a for a, b in itertools.pairwise(times)]
        assert gaps[-1] > gaps[0] * 2  # the delay between attempts grows
        assert server.paths().count("/v1") >= 4  # GET /v1 is read again after each failure

    def test_the_stream_comes_back_when_the_server_recovers(self, server, running):
        server.events_status = 503
        server.messages = [msg("1", rev=1, text="polled")]
        inbox, b = running(interval=0.05)
        assert _until(lambda: inbox._stream_failures >= 1)
        server.events_status = 200
        box = server.next_stream(timeout=8)
        box.put(ev(2, "message.created", msg("2", rev=2, text="live")))
        assert _until(lambda: "live" in _text(b))

    def test_a_non_stream_reply_is_refused_and_falls_back(self, server, running):
        server.events_type = "application/json"
        inbox, _b = running(interval=0.05)
        assert _until(lambda: inbox._stream_failures >= 1)

    @pytest.mark.parametrize(
        "garbage",
        [
            b"this is not http\r\n\r\n",
            b"HTTP/1.1 abc OK\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000,
            b"",  # the server hangs up without answering
        ],
        ids=["not-http", "bad-status", "oversized-header", "silent-hangup"],
    )
    def test_garbage_replies_are_contained(self, server, running, garbage):
        server.events_garbage = garbage
        server.messages = [msg("1", text="polled")]
        inbox, b = running(interval=0.05)
        assert _until(lambda: inbox._stream_failures >= 1)
        assert inbox._thread is not None and inbox._thread.is_alive()
        assert "polled" in _text(b)

    def test_the_servers_retry_hint_floors_only_the_stream_delay(self, server, running):
        server.preamble = True  # retry: 3000
        inbox, _b = running(interval=0.05)
        box = server.next_stream()
        assert _until(lambda: inbox._retry_hint == 3.0)
        box.put(END)  # the stream ends at once: it never proved stable
        assert _until(lambda: inbox._stream_failures >= 1)
        assert inbox._stream_delay() >= 3.0
        assert inbox.next_delay() == 0.05  # snapshot polling is not slowed down by it


class TestBackoffArithmetic:
    def test_the_retry_hint_does_not_slow_snapshot_backoff(self):
        inbox = AprsdInbox("http://127.0.0.1:1", TOKEN, RecBuf(), interval=0.05)
        inbox._retry_hint = 3.0
        inbox._failures = 1
        assert inbox.next_delay() == pytest.approx(0.1)  # interval * 2, the hint is for streams

    def test_stream_delay_doubles_is_capped_and_floored_by_the_hint(self):
        inbox = AprsdInbox("http://127.0.0.1:1", TOKEN, RecBuf(), interval=3.0)
        delays = []
        for n in range(1, 8):
            inbox._stream_failures = n
            delays.append(inbox._stream_delay())
        assert delays[:3] == [6.0, 12.0, 24.0]
        assert max(delays) == aprsd_module._MAX_BACKOFF
        inbox._stream_failures = 1
        inbox._retry_hint = 30.0
        assert inbox._stream_delay() == 30.0


class TestReconnect:
    def test_a_stream_that_was_up_and_dropped_goes_stale_then_recovers_and_resumes(
        self, server, running, unstable_is_stable
    ):
        server.messages = [msg("1", rev=1, text="kept")]
        _inbox, b = running(interval=0.05)
        box = server.next_stream()
        box.put(ev(7, "message.created", msg("2", rev=7, text="live")))
        assert _until(lambda: "live" in _text(b))
        box.put(END)  # aprsd stops: every stream is closed
        assert _until(lambda: any("closed" in s for s in b.error_statuses()))
        stale = [(s, t) for s, t in b.statuses if "closed" in s]
        assert stale[0][1] is not None  # marked stale with the time of the last contact
        box2 = server.next_stream()  # the client reconnects on its own
        assert server.event_requests()[1]["Last-Event-ID"] == "7"
        assert _until(lambda: b.statuses[-1][0] == "")  # and the status is cleared again
        box2.put(ev(8, "message.created", msg("3", rev=8, text="after-restart")))
        assert _until(lambda: "after-restart" in _text(b))
        assert "kept" in _text(b)

    def test_a_dropped_stable_stream_backs_off(self, server, running, unstable_is_stable):
        inbox, _b = running(interval=0.5)
        box = server.next_stream()
        box.put(END)
        assert _until(lambda: inbox._failures >= 1)
        assert inbox.next_delay() >= 1.0  # interval * 2

    def test_a_failed_stream_is_closed_not_leaked(self, server, running):
        inbox, _b = running(interval=30.0)  # long backoff: no reconnect during the check
        box = server.next_stream()
        box.put(END)
        assert _until(lambda: inbox._stream_failures >= 1 and inbox._stream is None)

    def test_a_keepalive_only_stream_that_stays_up_is_never_failed(self, server, running):
        inbox, b = running(interval=0.05)
        box = server.next_stream()
        for _ in range(5):
            box.put(": keepalive\n\n")
            time.sleep(0.05)
        assert inbox._stream_failures == 0 and inbox._failures == 0
        assert b.error_statuses() == []


class TestRequestHardening:
    def test_a_redirect_is_an_error_and_the_token_is_not_forwarded(self, server):
        other = FakeAprsd()
        try:
            server.messages_redirect = other.url + "/v1/messages"
            b = RecBuf()
            AprsdInbox(server.url, TOKEN, b).poll_once()
            assert other.paths() == []  # nothing was sent to the redirect target
            assert any("302" in s for s in b.error_statuses())
        finally:
            other.close()

    def test_a_token_with_a_line_break_never_reaches_the_wire(self, server):
        inbox = AprsdInbox(server.url, "abc\r\nX-Evil: 1", RecBuf())
        with pytest.raises(ValueError, match="line break"):
            inbox._open_stream()
        assert server.event_requests() == []

    def test_diagnose_is_off_in_the_log_file(self, monkeypatch, tmp_path):
        # loguru's diagnose=True would print local variables (the token) in a traceback.
        from types import SimpleNamespace

        from rigtop import cli

        seen: dict = {}
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cli.logger, "remove", lambda *a, **k: None)
        monkeypatch.setattr(cli.logger, "add", lambda *a, **k: seen.update(k))
        cli._setup_logging(SimpleNamespace(log_level=SimpleNamespace(value="INFO")))
        assert seen["diagnose"] is False


class TestShutdown:
    def test_stop_ends_the_worker_while_blocked_on_a_silent_stream(self, server):
        inbox = AprsdInbox(server.url, TOKEN, RecBuf(), interval=60.0)
        inbox.start()
        server.next_stream()  # connected, and the server now says nothing at all
        t0 = time.monotonic()
        inbox.stop(wait=3)
        assert inbox._thread is not None and not inbox._thread.is_alive()
        assert time.monotonic() - t0 < 3  # not the 45 s idle limit

    def test_the_worker_closes_its_own_socket_stop_only_wakes_it(self, server):
        inbox = AprsdInbox(server.url, TOKEN, RecBuf(), interval=60.0)
        inbox.start()
        server.next_stream()
        reader = inbox._stream
        assert reader is not None
        closed: list[int] = []
        real_close = reader.close
        reader.close = lambda: (closed.append(threading.get_ident()), real_close())[1]
        inbox.stop(wait=3)
        # Closed by the worker, never by stop()'s caller. It may close the reader twice: when stop()
        # lands while the response head is still being read, open_event_stream closes it on its
        # error path and the worker's finally closes it again (harmless: closing a socket twice).
        assert closed
        assert set(closed) == {inbox._thread.ident}

    def test_stop_during_the_backoff_wait_still_ends_the_worker(self, server, unstable_is_stable):
        inbox = AprsdInbox(server.url, TOKEN, RecBuf(), interval=30.0)
        inbox.start()
        box = server.next_stream()
        box.put(END)
        assert _until(lambda: inbox._failures >= 1)
        inbox.stop(wait=3)
        assert inbox._thread is not None and not inbox._thread.is_alive()
