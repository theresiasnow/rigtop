"""The standalone event-stream transport (rigtop.sources.sse): parser, reader, request."""

from __future__ import annotations

import threading
import time

import pytest

import rigtop.sources.sse as sse
from rigtop.sources.sse import (
    MAX_EVENT,
    MAX_LINE,
    SseEvent,
    StreamReader,
    ascii_int,
    iter_sse,
    open_event_stream,
)


class _Lines:
    def __init__(self, text: str | bytes):
        raw = text.encode() if isinstance(text, str) else text
        self._lines = raw.splitlines(keepends=True)

    def readline(self):
        return self._lines.pop(0) if self._lines else b""


def _events(text: str):
    return [x for x in iter_sse(_Lines(text)) if isinstance(x, SseEvent)]


class TestParser:
    def test_basic_event(self):
        assert _events('id: 18\nevent: message.updated\ndata: {"a": 1}\n\n') == [
            SseEvent("18", "message.updated", '{"a": 1}')
        ]

    def test_multiline_data_is_joined_and_crlf_is_accepted(self):
        assert _events("id: 1\r\nevent: x\r\ndata: a\r\ndata: b\r\n\r\n") == [
            SseEvent("1", "x", "a\nb")
        ]

    def test_comments_do_not_dispatch_but_prove_liveness(self):
        items = list(iter_sse(_Lines(": keepalive\n\n")))
        assert not any(isinstance(x, SseEvent) for x in items)
        assert None in items  # the caller learns the peer is alive

    def test_retry_hint_is_seconds(self):
        assert 3.0 in list(iter_sse(_Lines("retry: 3000\n\n")))

    def test_event_without_data_is_not_dispatched(self):
        assert _events("id: 5\nevent: x\n\n") == []

    def test_unknown_fields_and_a_missing_space_are_tolerated(self):
        got = _events('id:7\nevent:message.created\nfoo: bar\ndata:{"id": "a"}\n\n')
        assert got == [SseEvent("7", "message.created", '{"id": "a"}')]

    def test_non_ascii_digits_in_retry_are_ignored_not_fatal(self):
        items = list(iter_sse(_Lines("retry: ²\n\nretry: ٣\n\n")))
        assert not any(isinstance(x, float) for x in items)

    def test_an_event_that_never_ends_is_refused_at_the_size_cap(self):
        chunk = "data: " + "x" * 4096 + "\n"
        text = chunk * (MAX_EVENT // 4096 + 2)  # many data lines, never a blank line
        with pytest.raises(ValueError, match="oversized event"):
            list(iter_sse(_Lines(text)))

    def test_an_event_just_under_the_cap_is_accepted(self):
        data = "x" * (MAX_EVENT - 100)
        assert len(_events(f"data: {data}\n\n")) == 1


class TestAsciiInt:
    @pytest.mark.parametrize("v", ["0", "7", "18446744073709551615"])
    def test_plain_digits(self, v):
        assert ascii_int(v) == int(v)

    @pytest.mark.parametrize("v", ["", "²", "٣", "-1", "1.5", "0x10", " 1", "１２"])
    def test_everything_else_is_none_not_an_exception(self, v):
        assert ascii_int(v) is None


class _ScriptedSock:
    """recv() hands out the scripted pieces, then behaves like a silent or closed peer."""

    def __init__(self, pieces, then="eof"):
        self.pieces = list(pieces)
        self.then = then
        self.timeout = None
        self.sent: list[bytes] = []
        self.closed = 0
        self.shutdowns = 0

    def settimeout(self, t):
        self.timeout = t

    def recv(self, n):
        if self.pieces:
            return self.pieces.pop(0)
        if self.then == "eof":
            return b""
        time.sleep(self.timeout or 0.01)
        raise TimeoutError

    def sendall(self, data):
        self.sent.append(data)

    def shutdown(self, how):
        self.shutdowns += 1

    def close(self):
        self.closed += 1


def _reader(pieces, then="eof", idle=5.0, stop=None):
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
        r = _reader([HEAD + b"2\r\nda\r\n3\r\nta:\r\n3\r\n 1\n\r\n0\r\n\r\n"])
        r.read_head()
        assert _all_lines(r) == [b"data: 1\n"]

    def test_a_chunk_arriving_in_pieces_yields_complete_lines_without_waiting(self):
        # 10-byte chunk, 8 bytes delivered, then silence: "ab\n" must come from the buffer.
        r = _reader([HEAD + b"a\r\nab\ncd"], then="silent", idle=0.3)
        r.read_head()
        assert r.readline() == b"ab\n"

    def test_the_zero_chunk_ends_the_body_not_the_socket_closing(self):
        r = _reader([HEAD + b"3\r\nx\n\n\r\n0\r\n\r\n"], then="silent", idle=30.0)
        r.read_head()
        t0 = time.monotonic()
        assert _all_lines(r) == [b"x\n", b"\n"]
        assert time.monotonic() - t0 < 2.0  # no waiting for a peer that is still connected

    @pytest.mark.parametrize(
        "body",
        [
            b"zz\r\nxx\r\n",  # not hex
            b"\r\nxx\r\n",  # empty size
            b"123456789\r\nxx\r\n",  # absurd size
            b"3\r\nabcXY0\r\n\r\n",  # no CRLF after the payload
            b"1;" + b"e" * 64,  # a size line that never ends
        ],
        ids=["not-hex", "empty", "huge", "bad-crlf", "endless-size-line"],
    )
    def test_malformed_chunk_framing_is_an_error(self, body):
        r = _reader([HEAD + body], then="silent", idle=0.5)
        r.read_head()
        with pytest.raises(OSError, match="malformed chunk"):
            _all_lines(r)

    @pytest.mark.parametrize("chunked", [False, True])
    def test_a_line_without_a_newline_is_cut_off_at_the_cap(self, chunked):
        head = HEAD if chunked else b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
        piece = b"x" * 4000
        body = piece * (MAX_LINE // 4000 + 3)
        if chunked:
            body = b"".join(f"{len(piece):x}\r\n".encode() + piece + b"\r\n" for _ in range(20))
            body *= MAX_LINE // (4000 * 20) + 2
        pieces = [head] + [body[i : i + 4096] for i in range(0, len(body), 4096)]
        r = _reader(pieces, then="silent", idle=0.5)
        r.read_head()
        with pytest.raises(OSError, match="oversized event line"):
            r.readline()

    def test_an_oversized_response_header_is_refused(self):
        r = _reader([b"HTTP/1.1 200 OK\r\nX: " + b"a" * (sse.MAX_HEAD + 10)])
        with pytest.raises(OSError, match="oversized response header"):
            r.read_head()

    @pytest.mark.parametrize(
        "status_line",
        [b"HTTP/1.1 abc OK", "HTTP/1.1 ٢٠٠ OK".encode(), b"not http", b"HTTP/1.1"],
    )
    def test_a_broken_status_line_is_an_error(self, status_line):
        with pytest.raises(OSError, match="broken reply"):
            _reader([status_line + b"\r\n\r\n"]).read_head()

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

    def test_wake_shuts_down_but_leaves_closing_to_the_owner(self):
        r = _reader([])
        r.wake()
        assert (r._sock.shutdowns, r._sock.closed) == (1, 0)
        r.close()
        assert r._sock.closed == 1


class _Ctx:
    def __init__(self, fail=False):
        self.fail = fail
        self.server_hostname = None

    def wrap_socket(self, raw, server_hostname=None):
        self.server_hostname = server_hostname
        if self.fail:
            raise OSError("handshake failed")
        return raw


@pytest.fixture
def wire(monkeypatch):
    """Capture what open_event_stream connects to and sends; the peer answers with a head."""
    seen: dict = {}
    sock = _ScriptedSock([b"HTTP/1.0 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"], "silent")

    def create_connection(addr, timeout=None):
        seen["addr"] = addr
        return sock

    monkeypatch.setattr(sse.socket, "create_connection", create_connection)
    seen["sock"] = sock
    return seen


def _open(url, headers=None, **kw):
    return open_event_stream(
        url, "/v1/events", headers or {"Authorization": "Bearer t"}, threading.Event(), 5.0, **kw
    )


def _request(wire) -> str:
    return b"".join(wire["sock"].sent).decode()


class TestOpenEventStream:
    @pytest.mark.parametrize(
        ("url", "addr", "host_header"),
        [
            ("http://127.0.0.1:8745", ("127.0.0.1", 8745), "127.0.0.1:8745"),
            ("http://localhost", ("localhost", 80), "localhost"),
            ("http://[::1]:8745", ("::1", 8745), "[::1]:8745"),
            ("http://[::1]", ("::1", 80), "[::1]"),
            ("http://127.0.0.1:8745/base/", ("127.0.0.1", 8745), "127.0.0.1:8745"),
        ],
    )
    def test_address_and_host_header(self, wire, url, addr, host_header):
        _open(url)
        assert wire["addr"] == addr
        assert f"\r\nHost: {host_header}\r\n" in _request(wire)

    def test_path_is_joined_to_the_base_and_headers_are_sent(self, wire):
        _open("http://127.0.0.1:8745/base/", {"Authorization": "Bearer t", "Last-Event-ID": "9"})
        req = _request(wire)
        assert req.startswith("GET /base/v1/events HTTP/1.1\r\n")
        assert "\r\nAuthorization: Bearer t\r\n" in req and "\r\nLast-Event-ID: 9\r\n" in req
        assert "\r\nConnection: close\r\n\r\n" in req

    def test_https_uses_port_443_and_verifies_the_host_name(self, wire, monkeypatch):
        ctx = _Ctx()
        monkeypatch.setattr(sse.ssl, "create_default_context", lambda: ctx)
        _open("https://aprsd.example")
        assert wire["addr"] == ("aprsd.example", 443)
        assert ctx.server_hostname == "aprsd.example"

    def test_a_failed_tls_handshake_closes_the_raw_socket(self, wire, monkeypatch):
        monkeypatch.setattr(sse.ssl, "create_default_context", lambda: _Ctx(fail=True))
        with pytest.raises(OSError, match="handshake"):
            _open("https://aprsd.example")
        assert wire["sock"].closed == 1

    @pytest.mark.parametrize(
        "headers",
        [{"Authorization": "Bearer a\r\nX-Evil: 1"}, {"X": "a\nb"}, {"X": "\r"}],
    )
    def test_a_line_break_in_a_header_value_never_reaches_the_wire(self, wire, headers):
        with pytest.raises(ValueError, match="line break"):
            _open("http://127.0.0.1:1", headers)
        assert "addr" not in wire  # refused before connecting

    def test_a_line_break_in_the_url_cannot_add_a_request_line(self, wire):
        # urlsplit drops CR and LF from the url, so the path stays on one request line.
        _open("http://127.0.0.1:1/a\r\nX-Evil: 1")
        req = _request(wire)
        assert req.startswith("GET /aX-Evil: 1/v1/events HTTP/1.1\r\n")
        assert "\r\nX-Evil:" not in req

    def test_a_url_without_a_host_is_refused(self, wire):
        with pytest.raises(ValueError, match="no host"):
            _open("http:///x")

    def test_on_open_sees_the_reader_before_the_request_is_sent(self, wire):
        order: list[str] = []
        sock = wire["sock"]
        real = sock.sendall
        sock.sendall = lambda data: (order.append("send"), real(data))[1]
        _open("http://127.0.0.1:1", on_open=lambda r: order.append("open"))
        assert order == ["open", "send"]

    def test_a_failure_while_answering_closes_the_socket(self, wire):
        wire["sock"].pieces = [b"HTTP/1.0 abc\r\n\r\n"]
        with pytest.raises(OSError, match="broken reply"):
            _open("http://127.0.0.1:1")
        assert wire["sock"].closed == 1

    def test_status_and_headers_are_returned_for_the_caller_to_judge(self, wire):
        wire["sock"].pieces = [b"HTTP/1.0 503 Busy\r\nContent-Type: application/json\r\n\r\n"]
        r = _open("http://127.0.0.1:1")
        assert (r.status, r.headers["content-type"]) == (503, "application/json")

    def test_a_stop_requested_before_the_answer_ends_the_open(self, wire):
        stop = threading.Event()
        stop.set()
        wire["sock"].pieces = []
        with pytest.raises(OSError, match="stopped"):
            open_event_stream("http://127.0.0.1:1", "/v1/events", {}, stop, 5.0)
        assert wire["sock"].closed == 1
