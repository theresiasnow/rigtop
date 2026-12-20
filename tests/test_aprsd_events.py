"""aprsd event stream: snapshot, Last-Event-ID resume, resync, reconnect, shutdown.

A loopback fake serves /v1, /v1/messages and a controllable /v1/events (no real aprsd, no RF).
"""

from __future__ import annotations

import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rigtop.sinks.tui import MessageBuffer
from rigtop.sources.aprsd import AprsdInbox, SseEvent, iter_sse

TOKEN = "s3cret"
_END = object()  # tells a stream handler to close its connection


def _msg(i: str, *, state="sent", rev=0, created="2026-12-19T18:40:00Z", **kw) -> dict:
    return {
        "id": i,
        "direction": kw.pop("direction", "in"),
        "state": state,
        "peer": "W1AW",
        "text": kw.pop("text", f"text-{i}"),
        "msgno": "",
        "created": created,
        "rev": rev,
        **kw,
    }


class FakeAprsd:
    def __init__(self) -> None:
        self.messages: list[dict] = []  # newest first, like the real API
        self.capabilities = ["messages", "routes", "events"]
        self.events_status = 200
        self.events_type = "text/event-stream"
        self.events_chunked = False
        self.events_garbage: bytes | None = None  # reply with these raw bytes instead
        self.split_writes = False  # deliver each frame in two TCP writes
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.streams: queue.Queue = queue.Queue()  # one outbox per accepted stream
        self.stream_opened = threading.Event()
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                path = self.path.split("?")[0]
                with outer.lock:
                    outer.requests.append((path, dict(self.headers)))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._json(401, {"error": {"code": "unauthorized", "message": "no"}})
                if path == "/v1":
                    return self._json(
                        200,
                        {
                            "api_version": "1",
                            "app_version": "t",
                            "capabilities": outer.capabilities,
                        },
                    )
                if path == "/v1/messages":
                    return self._json(200, {"messages": outer.messages})
                if path == "/v1/events":
                    return self._events()
                return self._json(404, {})

            def _json(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _events(self):
                if outer.events_garbage is not None:
                    self.wfile.write(outer.events_garbage)
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if outer.events_status != 200:
                    return self._json(outer.events_status, {"error": {"code": "x", "message": "y"}})
                self.send_response(200)
                self.send_header("Content-Type", outer.events_type)
                self.send_header("Cache-Control", "no-cache")
                if outer.events_chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                box: queue.Queue = queue.Queue()
                outer.streams.put(box)
                outer.stream_opened.set()
                try:
                    while True:
                        item = box.get()
                        if item is _END:
                            if outer.events_chunked:
                                self.wfile.write(b"0\r\n\r\n")
                            self.close_connection = True
                            return
                        data = item.encode()
                        parts = [data[: len(data) // 2], data[len(data) // 2 :]]
                        for part in parts if outer.split_writes else [data]:
                            if outer.events_chunked:
                                part = f"{len(part):x}\r\n".encode() + part + b"\r\n"
                            self.wfile.write(part)
                            self.wfile.flush()
                            if outer.split_writes:
                                time.sleep(0.05)
                except OSError:
                    self.close_connection = True

            def log_message(self, *a):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self._srv.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._srv.server_port}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def next_stream(self, timeout=5.0) -> queue.Queue:
        return self.streams.get(timeout=timeout)

    def paths(self) -> list[str]:
        with self.lock:
            return [p for p, _ in self.requests]

    def event_requests(self) -> list[dict[str, str]]:
        with self.lock:
            return [h for p, h in self.requests if p == "/v1/events"]

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def ev(eid: int, name: str, data) -> str:
    payload = data if isinstance(data, str) else json.dumps(data)
    return f"id: {eid}\nevent: {name}\ndata: {payload}\n\n"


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


def _start(server, **kw) -> tuple[AprsdInbox, MessageBuffer]:
    b = MessageBuffer()
    inbox = AprsdInbox(server.url, TOKEN, b, interval=kw.pop("interval", 0.05), **kw)
    inbox.start()
    return inbox, b


@pytest.fixture
def running(server):
    started: list[AprsdInbox] = []

    def go(**kw):
        inbox, b = _start(server, **kw)
        started.append(inbox)
        return inbox, b

    yield go
    for i in started:
        i.stop(wait=3)


class TestParser:
    class _Resp:
        def __init__(self, text: str):
            self._lines = text.encode().splitlines(keepends=True)

        def readline(self):
            return self._lines.pop(0) if self._lines else b""

    def _events(self, text: str):
        return [x for x in iter_sse(self._Resp(text)) if isinstance(x, SseEvent)]

    def test_basic_event(self):
        got = self._events('id: 18\nevent: message.updated\ndata: {"a": 1}\n\n')
        assert got == [SseEvent("18", "message.updated", '{"a": 1}')]

    def test_multiline_data_is_joined_and_crlf_is_accepted(self):
        got = self._events("id: 1\r\nevent: x\r\ndata: a\r\ndata: b\r\n\r\n")
        assert got == [SseEvent("1", "x", "a\nb")]

    def test_comments_do_not_dispatch_but_prove_liveness(self):
        items = list(iter_sse(self._Resp(": keepalive\n\n")))
        assert not any(isinstance(x, SseEvent) for x in items)
        assert None in items  # the caller learns the peer is alive

    def test_retry_hint_is_seconds(self):
        assert 3.0 in list(iter_sse(self._Resp("retry: 3000\n\n")))

    def test_event_without_data_is_not_dispatched(self):
        assert self._events("id: 5\nevent: x\n\n") == []

    def test_unknown_fields_and_a_missing_space_are_tolerated(self):
        got = self._events('id:7\nevent:message.created\nfoo: bar\ndata:{"id": "a"}\n\n')
        assert got == [SseEvent("7", "message.created", '{"id": "a"}')]


class TestSnapshotThenStream:
    def test_new_and_updated_messages_arrive_without_polling(self, server, running):
        server.messages = [_msg("1", rev=4, text="old")]
        _inbox, b = running(interval=60.0)  # a poll interval this long proves it is the stream
        box = server.next_stream()
        assert _until(lambda: "old" in "".join(_lines(b)))
        box.put(ev(5, "message.created", _msg("2", rev=5, text="fresh")))
        assert _until(lambda: "fresh" in "".join(_lines(b)))
        box.put(ev(6, "message.updated", _msg("2", rev=6, state="received", text="fresh2")))
        assert _until(lambda: any("fresh2" in x for x in _lines(b)))
        assert len(b._msgs) == 2 and not any(
            x.endswith("fresh") for x in _lines(b)
        )  # updated, not duplicated
        assert server.paths().count("/v1/messages") == 1  # one snapshot, never re-polled

    def test_stream_resumes_from_the_highest_rev_in_the_snapshot(self, server, running):
        server.messages = [_msg("2", rev=9), _msg("1", rev=4)]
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
        server.messages = [_msg("1", text="polled")]
        running(interval=0.05)
        assert _until(lambda: server.paths().count("/v1/messages") >= 3)
        assert "/v1/events" not in server.paths()


class TestEventHandling:
    def test_unknown_events_and_route_changes_are_ignored(self, server, running):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "route.changed", {"route": "rf", "connected": True}))
        box.put(ev(2, "something.new", _msg("ghost", rev=2, text="not-a-message-event")))
        box.put(ev(3, "message.created", _msg("1", rev=3, text="after")))
        assert _until(lambda: "after" in "".join(_lines(b)))
        assert len(b._msgs) == 1  # the unknown event's message-shaped payload was not added
        assert "not-a-message-event" not in "".join(_lines(b))

    def test_malformed_event_data_is_skipped_not_fatal(self, server, running):
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "message.created", "{not json"))
        box.put(ev(2, "message.created", "[1, 2]"))
        box.put(ev(3, "message.created", {"no": "id"}))
        box.put(ev(4, "message.created", _msg("1", rev=4, text="survived")))
        assert _until(lambda: "survived" in "".join(_lines(b)))
        assert inbox._thread is not None and inbox._thread.is_alive()

    def test_keepalive_comments_are_ignored(self, server, running):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(": keepalive\n\n")
        box.put("retry: 3000\n\n")
        box.put(ev(1, "message.created", _msg("1", rev=1, text="ok")))
        assert _until(lambda: "ok" in "".join(_lines(b)))

    def test_a_keepalive_counts_as_contact(self, server, running):
        inbox, _b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: inbox._last_ok is not None)
        before = inbox._last_ok
        time.sleep(0.05)
        box.put(": keepalive\n\n")
        assert _until(lambda: inbox._last_ok > before)

    def test_an_update_for_a_message_the_snapshot_did_not_have_is_added(self, server, running):
        server.messages = [_msg("9", rev=9, created="2026-12-19T19:00:00Z", text="newer")]
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(
            ev(10, "message.updated", _msg("3", rev=10, created="2026-12-19T10:00:00Z", text="old"))
        )
        assert _until(lambda: len(b._msgs) == 2)
        assert "old" in _lines(b)[0] and "newer" in _lines(b)[1]  # oldest first

    def test_only_the_newest_messages_are_kept(self, server, running):
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        for n in range(1, 61):
            created = f"2026-12-19T18:{n // 60:02d}:{n % 60:02d}Z"
            box.put(
                ev(n, "message.created", _msg(f"m{n:02d}", rev=n, created=created, text=f"t{n}"))
            )
        assert _until(lambda: len(b._msgs) == 50 and "t60" in _lines(b)[-1])
        assert "t10" not in "".join(_lines(b)) and "t11" in _lines(b)[0]


class TestResync:
    def test_resync_lists_again_and_adopts_the_servers_id(self, server, running):
        server.messages = [_msg("1", rev=500, text="before")]
        inbox, b = running(interval=60.0)
        box = server.next_stream()
        assert _until(lambda: "before" in "".join(_lines(b)))
        # The server restarted with fewer events than our id: it names its own latest id.
        server.messages = [_msg("1", rev=3, text="before"), _msg("2", rev=3, text="missed")]
        box.put(ev(3, "resync", {"reason": "history_truncated"}))
        assert _until(lambda: "missed" in "".join(_lines(b)))
        assert inbox._last_id == 3  # lower than before, because the server said so
        assert server.paths().count("/v1/messages") == 2
        box.put(ev(4, "message.created", _msg("3", rev=4, text="carry-on")))
        assert _until(lambda: "carry-on" in "".join(_lines(b)))  # same stream carries on


class TestReconnect:
    def test_dropped_stream_goes_stale_then_recovers_and_resumes(self, server, running):
        server.messages = [_msg("1", rev=1, text="kept")]
        _inbox, b = running(interval=0.05)
        box = server.next_stream()
        box.put(ev(7, "message.created", _msg("2", rev=7, text="live")))
        assert _until(lambda: "live" in "".join(_lines(b)))
        box.put(_END)  # aprsd stops: every stream is closed
        assert _until(lambda: "closed" in b._status)
        assert "kept" in "".join(_lines(b))  # last good data stays on screen
        assert _until(lambda: b._status_last_ok is not None)  # marked stale with an age
        box2 = server.next_stream()  # the client reconnects on its own
        assert server.event_requests()[1]["Last-Event-ID"] in {"7"}
        assert _until(lambda: b._status == "")
        box2.put(ev(8, "message.created", _msg("3", rev=8, text="after-restart")))
        assert _until(lambda: "after-restart" in "".join(_lines(b)))

    def test_a_failed_stream_is_closed_not_leaked(self, server, running):
        inbox, _b = running(interval=30.0)  # long backoff: no reconnect during the check
        box = server.next_stream()
        box.put(_END)
        assert _until(lambda: inbox._failures >= 1)
        assert inbox._stream is None

    def test_reconnects_back_off(self, server, running):
        inbox, _b = running(interval=0.05)
        box = server.next_stream()
        box.put(_END)
        assert _until(lambda: inbox._failures >= 1)
        assert inbox.next_delay() >= 0.1

    def test_the_servers_retry_hint_sets_a_floor_for_the_delay(self, server, running):
        inbox, _b = running(interval=0.05)
        box = server.next_stream()
        box.put("retry: 3000\n\n")
        assert _until(lambda: inbox._retry_hint == 3.0)
        box.put(_END)
        assert _until(lambda: inbox._failures >= 1)
        assert inbox.next_delay() >= 3.0


class TestFailures:
    def test_wrong_token_on_events_is_a_clear_status(self, server, running):
        server.events_status = 401
        _inbox, b = running(interval=0.05)
        assert _until(lambda: "token" in b._status)

    def test_too_many_streams_is_a_status_not_a_crash(self, server, running):
        server.events_status = 503
        inbox, b = running(interval=0.05)
        assert _until(lambda: "503" in b._status)
        assert inbox._thread is not None and inbox._thread.is_alive()

    def test_a_non_stream_reply_is_refused(self, server, running):
        server.events_type = "application/json"
        _inbox, b = running(interval=0.05)
        assert _until(lambda: "not an event stream" in b._status)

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
        inbox, b = running(interval=0.05)
        assert _until(lambda: b._status != "")
        assert inbox._thread is not None and inbox._thread.is_alive()


class TestTransport:
    def test_chunked_streams_work(self, server, running):
        server.events_chunked = True
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "message.created", _msg("1", rev=1, text="chunky")))
        assert _until(lambda: "chunky" in "".join(_lines(b)))
        box.put(_END)
        assert _until(lambda: "closed" in b._status)  # the zero chunk ended it cleanly

    @pytest.mark.parametrize("chunked", [False, True])
    def test_frames_split_across_tcp_writes_are_reassembled(self, server, running, chunked):
        server.events_chunked = chunked
        server.split_writes = True
        _inbox, b = running(interval=60.0)
        box = server.next_stream()
        box.put(ev(1, "message.created", _msg("1", rev=1, text="in-two-halves")))
        assert _until(lambda: "in-two-halves" in "".join(_lines(b)))

    def test_host_header_names_the_loopback_authority(self, server, running):
        running(interval=60.0)
        server.next_stream()
        assert server.event_requests()[0]["Host"] == server.url.removeprefix("http://")

    @pytest.mark.parametrize("token", ["abc\r\nX-Evil: 1", "abc\nX-Evil: 1"])
    def test_a_token_with_a_line_break_never_reaches_the_wire(self, server, token):
        b = MessageBuffer()
        inbox = AprsdInbox(server.url, token, b)
        with pytest.raises(ValueError, match="line break"):
            inbox._open_stream()
        assert server.event_requests() == []


class _ScriptedSock:
    """recv() hands out the scripted pieces, then behaves like a silent or closed peer."""

    def __init__(self, pieces, then="eof"):
        self.pieces = list(pieces)
        self.then = then
        self.timeout = None

    def settimeout(self, t):
        self.timeout = t

    def recv(self, n):
        if self.pieces:
            return self.pieces.pop(0)
        if self.then == "eof":
            return b""
        time.sleep(self.timeout or 0.01)
        raise TimeoutError

    def close(self):
        pass


def _reader(pieces, then="eof", idle=5.0, stop=None):
    from rigtop.sources.aprsd import StreamReader

    return StreamReader(_ScriptedSock(pieces, then), stop or threading.Event(), idle, poll=0.01)


def _all_lines(r):
    out = []
    while line := r.readline():
        out.append(line)
    return out


HEAD = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"


class TestStreamReader:
    def test_head_is_parsed_and_the_body_after_it_is_kept(self):
        r = _reader([b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\nid: 1\n\n"])
        r.read_head()
        assert (r.status, r.headers["content-type"]) == (200, "text/event-stream")
        assert _all_lines(r) == [b"id: 1\n", b"\n"]

    def test_chunked_body_one_byte_at_a_time(self):
        wire = HEAD + b"5\r\nid: 1\r\n3\r\n\nev\r\n6;ext=1\r\nent: x\r\n1\r\n\n\r\n0\r\n\r\n"
        r = _reader([wire[i : i + 1] for i in range(len(wire))])
        r.read_head()
        assert _all_lines(r) == [b"id: 1\n", b"event: x\n"]

    def test_a_line_split_across_chunks_is_joined(self):
        r = _reader(
            [HEAD + b"4\r\nda\r\n".replace(b"4", b"2") + b"3\r\nta:\r\n3\r\n 1\n\r\n0\r\n\r\n"]
        )
        r.read_head()
        assert _all_lines(r) == [b"data: 1\n"]

    def test_chunk_whose_payload_arrives_in_pieces_still_yields_complete_lines_promptly(self):
        # 10-byte chunk delivered 4 + 6 bytes: the first line must not wait for the socket.
        r = _reader([HEAD + b"a\r\nab\ncd"], then="silent", idle=0.3)
        r.read_head()
        assert r.readline() == b"ab\n"  # the peer is now silent: it must come from the buffer

    def test_malformed_chunk_size_is_an_error(self):
        r = _reader([HEAD + b"zz\r\nxx\r\n"])
        r.read_head()
        with pytest.raises(OSError, match="malformed chunk"):
            r.readline()

    def test_a_silent_peer_is_declared_dead_after_the_idle_limit(self):
        r = _reader([HEAD], then="silent", idle=0.15)
        r.read_head()
        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="silent"):
            r.readline()
        assert 0.1 < time.monotonic() - t0 < 2.0

    def test_a_stop_request_is_noticed_within_one_poll(self):
        stop = threading.Event()
        r = _reader([HEAD], then="silent", idle=30.0, stop=stop)
        r.read_head()
        threading.Timer(0.1, stop.set).start()
        t0 = time.monotonic()
        with pytest.raises(OSError, match="stopped"):
            r.readline()
        assert time.monotonic() - t0 < 2.0

    def test_eof_before_any_answer_is_an_error(self):
        with pytest.raises(OSError, match="before answering"):
            _reader([b"HTTP/1.1 200"]).read_head()


class TestShutdown:
    def test_stop_ends_the_worker_while_blocked_on_a_silent_stream(self, server):
        inbox, _b = _start(server, interval=60.0)
        server.next_stream()  # connected, and the server now says nothing at all
        t0 = time.monotonic()
        inbox.stop(wait=3)
        assert inbox._thread is not None and not inbox._thread.is_alive()
        assert time.monotonic() - t0 < 3  # not the 45 s read timeout

    def test_stop_during_the_backoff_wait_still_ends_the_worker(self, server):
        inbox, _b = _start(server, interval=30.0)
        box = server.next_stream()
        box.put(_END)
        assert _until(lambda: inbox._failures >= 1)
        inbox.stop(wait=3)
        assert inbox._thread is not None and not inbox._thread.is_alive()
