"""A loopback stand-in for aprsd's own-position API (no real aprsd, no GPS, no RF).

It mirrors the contract rigtop builds against (API v1, additive): `GET /v1` capabilities
`position` / `position_selection`, `GET /v1/position` (always 200) and
`PUT /v1/position/selection`, as strict as aprsd's docs/api.md (own-position section),
api.py and position/manager.py: 415 without an application/json Content-Type, 400 for a body that
is not a JSON object, 409 with no sources, 422 for unknown/forbidden keys (`source` with auto,
`preference` with pinned), unknown or duplicate names; names left out of a preference are
appended in the configured order and `[]` restores it; providers follow the preference order and
a provider's `mode` equals its `type`.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "s3cret"
LAT, LON = 59.123456, 18.654321  # sentinel coordinates: tests assert they are never logged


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

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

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
