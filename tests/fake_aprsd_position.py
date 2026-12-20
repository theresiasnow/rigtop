"""A loopback stand-in for aprsd's own-position API (no real aprsd, no GPS, no RF).

It mirrors the contract rigtop builds against (API v1, additive): `GET /v1` capabilities
`position` / `position_selection`, `GET /v1/position` (always 200) and
`PUT /v1/position/selection`, as strict as aprsd's docs/api.md (own-position section),
api.py and position/manager.py: 415 without an application/json Content-Type, 400 for a body that
is not a JSON object, 409 with no sources, 422 for unknown/forbidden keys (`source` with auto,
`preference` with pinned), unknown or duplicate names; names left out of a preference are
appended in the configured order and `[]` restores it; providers follow the preference order and
a provider's `mode` equals its `type`.

It also models `POST /v1/position` (a trusted local fix) as aprsd's PositionManager.accept_local
does: 409 `source_not_accepting` unless `source` is an enabled api-type source (`api_sources`),
422 `invalid_request` for unknown/missing fields, kind other than "local", non-numbers, bools,
non-finite numbers and a `time` that is not UTC; 422 `invalid_fix` for out-of-range or 0,0
positions, altitude outside -1000..100000, a time more than `clock_skew` ahead, older than
the source's `max_age` (`source_max_age`, else `max_age`) or older than the fix already held; a
post rejected for its content drops that source's earlier fix, one refused only for being older
does not. `held` is what aprsd would use.
"""

from __future__ import annotations

import json
import math
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "s3cret"
LAT, LON = 59.123456, 18.654321  # sentinel coordinates: tests assert they are never logged


def _refuse_constant(name: str):
    """aprsd answers 400 invalid_json to NaN/Infinity: json.loads must not accept them."""
    raise ValueError(name)


def dead_url() -> str:
    """A loopback URL nothing listens on."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def wait_for(cond, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("condition not reached")


def provider(name, type_="nmea-tcp", state="fix", age_s=1.5, **kw) -> dict:
    return {
        "name": name,
        "type": type_,
        "mode": kw.pop("mode", type_),
        "state": state,
        "detail": kw.pop("detail", ""),
        "time": "2026-12-20T15:00:00Z",
        "age_s": age_s,
        **kw,
    }


class FakePositionAprsd:
    def __init__(self) -> None:
        self.api_version = "1"
        self.capabilities = ["messages", "routes", "events", "position", "position_selection"]
        self.providers = [
            provider("tbeam"),
            provider("lilygo", state="stale", age_s=40),
            provider("fixed", "static", age_s=None),
        ]
        self.note: str | None = None  # selection.note (additive; null when absent)
        self.mode = "auto"
        self.pinned: str | None = None
        self.preference: list[str] = ["tbeam", "lilygo", "fixed"]
        self.configured: list[str] = list(self.preference)  # the configured base order
        self.position_status = 200  # status for GET /v1/position (error body when not 200)
        self.position_body: object | None = None  # raw override of the GET body
        self.put_status: int | None = None  # force this status on PUT with an error body
        self.put_code = "invalid_request"
        self.put_message = "bad selection"
        self.put_raw: bytes | None = None  # answer a good PUT with these raw bytes
        self.delay = 0.0  # seconds to sit on a PUT before answering
        self.selection_route = True  # False: an aprsd that predates the route (404, empty body)
        self.hangup_put = False  # read the PUT, then close the socket without any reply
        self.raw_put: bytes | None = None  # answer a PUT with exactly these bytes (no framing)
        self.raw_get: bytes | None = None  # answer GET /v1/position with exactly these bytes
        self.get_body_bytes: bytes | None = None  # a 200 body for GET /v1/position, verbatim
        self.extra_fields = {"future_field": {"x": 1}}  # unknown additions must be ignored
        self.requests: list[tuple[str, str, dict]] = []  # (method, path, json body)
        self.api_sources: set[str] = {"ic705"}  # enabled sources with type = "api"
        self.held: dict[str, dict] = {}  # source -> the fix aprsd currently holds
        self.post_headers: list[dict[str, str]] = []  # headers of every POST /v1/position
        self.post_raw: list[bytes] = []  # the raw body of every POST
        self.post_status: int | None = None  # force this status on POST with an error body
        self.post_code = "internal_error"
        self.post_delay = 0.0  # seconds to sit on a POST before answering
        self.hangup_post = False  # read the POST, then close the socket without any reply
        self.post_times: list[float] = []  # time.monotonic() at which each POST arrived
        self.wall = lambda: datetime.now(UTC)  # aprsd's wall clock (tests may pin it)
        self.max_age = 30.0  # [position] max_age, the default freshness of every source
        self.source_max_age: dict[str, float] = {}  # a source's own max_age (max_age_for)
        self.clock_skew = 5.0
        self.put_threads: list[str] = []
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def _auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._json(401, {"error": {"code": "unauthorized", "message": "no"}})
                    return False
                return True

            def _json(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path = self.path.split("?")[0]
                with outer.lock:
                    outer.requests.append(("GET", path, {}))
                if not self._auth():
                    return
                if path == "/v1":
                    return self._json(
                        200,
                        {
                            "api_version": outer.api_version,
                            "app_version": "t",
                            "capabilities": outer.capabilities,
                        },
                    )
                if path == "/v1/position":
                    if outer.raw_get is not None:
                        self.wfile.write(outer.raw_get)
                        return
                    if outer.get_body_bytes is not None:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(outer.get_body_bytes)))
                        self.end_headers()
                        self.wfile.write(outer.get_body_bytes)
                        return
                    if outer.position_status != 200:
                        return self._json(
                            outer.position_status, {"error": {"code": "x", "message": "y"}}
                        )
                    if outer.position_body is not None:
                        return self._json(200, outer.position_body)
                    return self._json(200, outer.body())
                return self._json(404, {})

            def do_PUT(self):
                path = self.path.split("?")[0]
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n)
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    payload = None
                with outer.lock:
                    outer.requests.append(("PUT", path, payload if payload is not None else {}))
                    outer.put_threads.append(threading.current_thread().name)
                if not self._auth():
                    return
                if outer.hangup_put:
                    self.connection.shutdown(2)  # SHUT_RDWR: the peer sees EOF, no reply
                    return
                if outer.raw_put is not None:
                    self.wfile.write(outer.raw_put)
                    return
                if outer.delay:
                    time.sleep(outer.delay)
                if path != "/v1/position/selection" or not outer.selection_route:
                    return self._json(404, {})
                ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    return self._json(
                        415,
                        {"error": {"code": "unsupported_media_type", "message": "not JSON"}},
                    )
                if not isinstance(payload, dict):
                    return self._json(
                        400, {"error": {"code": "invalid_json", "message": "not an object"}}
                    )
                if outer.put_status is not None:
                    return self._json(
                        outer.put_status,
                        {"error": {"code": outer.put_code, "message": outer.put_message}},
                    )
                status, code, err = outer.apply(payload)
                if err:
                    return self._json(status, {"error": {"code": code, "message": err}})
                if outer.put_raw is not None:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(outer.put_raw)))
                    self.end_headers()
                    self.wfile.write(outer.put_raw)
                    return
                return self._json(200, outer.body())

            def do_POST(self):
                path = self.path.split("?")[0]
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n)
                try:
                    payload = json.loads(raw or b"{}", parse_constant=_refuse_constant)
                except ValueError:
                    payload = None
                with outer.lock:
                    outer.requests.append(("POST", path, payload if payload is not None else {}))
                    if path == "/v1/position":
                        outer.post_headers.append(dict(self.headers))
                        outer.post_raw.append(raw)
                        outer.post_times.append(time.monotonic())
                if not self._auth():
                    return
                if path != "/v1/position":
                    return self._json(404, {})
                if outer.hangup_post:
                    self.connection.shutdown(2)
                    return
                if outer.post_delay:
                    time.sleep(outer.post_delay)
                ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    return self._json(
                        415, {"error": {"code": "unsupported_media_type", "message": "not JSON"}}
                    )
                if not isinstance(payload, dict):
                    return self._json(
                        400, {"error": {"code": "invalid_json", "message": "not an object"}}
                    )
                if outer.post_status is not None:
                    return self._json(
                        outer.post_status, {"error": {"code": outer.post_code, "message": "x"}}
                    )
                status, code, err = outer.accept_local(payload)
                if err:
                    return self._json(status, {"error": {"code": code, "message": err}})
                return self._json(
                    200,
                    {"accepted": True, "source": payload["source"], "position": outer.body()},
                )

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    def accept_local(self, body: dict) -> tuple[int, str, str]:
        """aprsd's PositionManager.accept_local: (status, code, message), message "" = accepted."""
        bad = "invalid_request"
        unknown = sorted(set(body) - {"lat", "lon", "alt", "time", "source", "kind"})
        if unknown:
            return 422, bad, f"unknown field(s): {', '.join(unknown)}"
        missing = [k for k in ("lat", "lon", "time", "source", "kind") if k not in body]
        if missing:
            return 422, bad, f"missing field(s): {', '.join(missing)}"
        if body["kind"] != "local":
            return 422, bad, 'kind must be "local"'
        source = body["source"]
        if not isinstance(source, str):
            return 422, bad, "source must be a string"
        if source not in self.api_sources:
            return 409, "source_not_accepting", "provider is not enabled with mode = api"
        nums: dict[str, float] = {}
        for key in ("lat", "lon", "alt"):
            val = body.get(key)
            if val is None and key == "alt":
                continue
            if isinstance(val, bool) or not isinstance(val, int | float):
                return 422, bad, f"{key} must be a number"
            try:
                nums[key] = float(val)
            except OverflowError:
                return 422, bad, f"{key} must be finite"
            if not math.isfinite(nums[key]):
                return 422, bad, f"{key} must be finite"
        t = body["time"]
        if not isinstance(t, str) or len(t) > 40:
            return 422, bad, "time must be an ISO 8601 UTC string"
        try:
            observed = datetime.fromisoformat(t)
        except ValueError:
            return 422, bad, "time must be an ISO 8601 UTC string"
        if observed.tzinfo is None or observed.utcoffset() != timedelta(0):
            return 422, bad, "time must be UTC (end with Z)"
        observed = observed.astimezone(UTC)
        now = self.wall()
        reason = ""
        if not (-90.0 <= nums["lat"] <= 90.0 and -180.0 <= nums["lon"] <= 180.0):
            reason = "position is out of range"
        elif nums["lat"] == 0.0 and nums["lon"] == 0.0:
            reason = "position 0,0 is a receiver default, not a fix"
        elif "alt" in nums and not -1000.0 <= nums["alt"] <= 100000.0:
            reason = "altitude is out of range"
        elif observed > now + timedelta(seconds=self.clock_skew):
            reason = "fix timestamp is in the future"
        elif now - observed > timedelta(seconds=self.max_age_for(source)):
            reason = "fix is stale"
        if reason:
            self.held.pop(source, None)  # a post rejected for its content drops the earlier fix
            return 422, "invalid_fix", reason
        held = self.held.get(source)
        if held is not None and observed < held["observed"]:
            return 422, "invalid_fix", "fix is older than the one already held"
        self.held[source] = {**nums, "observed": observed}
        return 200, "", ""

    def max_age_for(self, source: str) -> float:
        """aprsd's PositionConfig.max_age_for: the source's own window, else the default."""
        return self.source_max_age.get(source, self.max_age)

    def posts(self) -> list[dict]:
        return [b for m, p, b in self.requests if m == "POST" and p == "/v1/position"]

    def apply(self, payload: dict) -> tuple[int, str, str]:
        """aprsd's PositionManager.set_selection: (status, code, message), message "" = applied.

        Validation first, so a refused request changes nothing.
        """
        names = [p["name"] for p in self.providers]
        if not names:
            return 409, "no_position_sources", "no position source is enabled"
        bad = "invalid_request"
        unknown = sorted(set(payload) - {"mode", "source", "preference"})
        if unknown:
            return 422, bad, f"unknown field(s): {', '.join(unknown)}"
        mode = payload.get("mode")
        if mode not in ("auto", "pinned") or not isinstance(mode, str):
            return 422, bad, "mode must be auto or pinned"
        if mode == "pinned":
            if "preference" in payload:
                return 422, bad, "preference is not allowed with mode pinned"
            if payload.get("source") not in names or not isinstance(payload.get("source"), str):
                return 422, bad, "source is an unknown source"
            self.mode, self.pinned = "pinned", payload["source"]
        else:
            if "source" in payload:
                return 422, bad, "source is not allowed with mode auto"
            order = None
            if "preference" in payload:
                pref = payload["preference"]
                if not isinstance(pref, list):
                    return 422, bad, "preference must be a list of source names"
                if any(not isinstance(n, str) or n not in names for n in pref):
                    return 422, bad, "preference entry is an unknown source"
                if len(set(pref)) != len(pref):
                    return 422, bad, "preference lists a source more than once"
                order = pref + [n for n in self.configured if n not in pref]
            if order is not None:
                self.preference = order
            self.mode, self.pinned = "auto", None
        self.note = None  # a successful selection clears aprsd's note
        return 200, "", ""

    def active(self) -> dict | None:
        by_name = {p["name"]: p for p in self.providers}
        usable = ("fix",)
        if self.mode == "pinned":
            p = by_name[self.pinned]
            return p if p["state"] in usable or p["type"] == "static" else None
        for n in self.preference:
            p = by_name.get(n)
            if p and (p["state"] in usable or p["type"] == "static"):
                return p
        return None

    def body(self) -> dict:
        act = self.active()
        return {
            "selected": act["name"] if act else None,
            "fix_state": (("static" if act["type"] == "static" else "fix") if act else "none"),
            "time": "2026-12-20T15:00:00Z" if act else None,
            "age_s": act["age_s"] if act else None,
            "lat": LAT if act else None,
            "lon": LON if act else None,
            "alt": 12.0 if act else None,
            "locator": "JO99bc" if act else None,
            "selection": {
                "mode": self.mode,
                "pinned": self.pinned,
                "preference": self.preference,
                "note": self.note,
            },
            "providers": sorted(  # aprsd lists providers in preference order
                self.providers, key=lambda p: self._rank(p["name"])
            ),
            **self.extra_fields,
        }

    def _rank(self, name: str) -> int:
        return self.preference.index(name) if name in self.preference else len(self.preference)

    def puts(self) -> list[dict]:
        return [b for m, _, b in self.requests if m == "PUT"]

    def __enter__(self) -> FakePositionAprsd:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
