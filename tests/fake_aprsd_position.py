"""A loopback stand-in for aprsd's own-position API (no real aprsd, no GPS, no RF).

It mirrors the contract rigtop builds against (API v1, additive): `GET /v1` capabilities
`position` / `position_selection`, `GET /v1/position` (always 200) and
`PUT /v1/position/selection` with the 422 / 409 / 401 / 405 error shapes.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "s3cret"
LAT, LON = 59.123456, 18.654321  # sentinel coordinates: tests assert they are never logged


def provider(name, type_="nmea-tcp", state="fix", age_s=1.5, **kw) -> dict:
    return {
        "name": name,
        "type": type_,
        "mode": kw.pop("mode", "local"),
        "state": state,
        "detail": kw.pop("detail", ""),
        "time": "2026-12-20T15:00:00Z",
        "age_s": age_s,
        **kw,
    }


class FakePositionAprsd:
    def __init__(self) -> None:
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
        self.position_status = 200  # status for GET /v1/position (error body when not 200)
        self.position_body: object | None = None  # raw override of the GET body
        self.put_status: int | None = None  # force this status on PUT with an error body
        self.put_code = "invalid_request"
        self.put_message = "bad selection"
        self.put_raw: bytes | None = None  # answer a good PUT with these raw bytes
        self.delay = 0.0  # seconds to sit on a PUT before answering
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
                            "api_version": "1",
                            "app_version": "t",
                            "capabilities": outer.capabilities,
                        },
                    )
                if path == "/v1/position":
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
                try:
                    payload = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    payload = {}
                with outer.lock:
                    outer.requests.append(("PUT", path, payload))
                    outer.put_threads.append(threading.current_thread().name)
                if not self._auth():
                    return
                if outer.delay:
                    time.sleep(outer.delay)
                if path != "/v1/position/selection":
                    return self._json(404, {})
                if outer.put_status is not None:
                    return self._json(
                        outer.put_status,
                        {"error": {"code": outer.put_code, "message": outer.put_message}},
                    )
                err = outer.apply(payload)
                if err:
                    return self._json(422, {"error": {"code": "invalid_request", "message": err}})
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

    def apply(self, payload: dict) -> str:
        names = [p["name"] for p in self.providers]
        mode = payload.get("mode")
        if mode == "pinned":
            if payload.get("source") not in names:
                return "unknown source"
            self.mode, self.pinned = "pinned", payload["source"]
        elif mode == "auto":
            pref = payload.get("preference")
            if pref is not None:
                if not isinstance(pref, list) or any(n not in names for n in pref):
                    return "unknown source in preference"
                self.preference = pref
            self.mode, self.pinned = "auto", None
        else:
            return "mode must be auto or pinned"
        return ""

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
            "providers": self.providers,
            **self.extra_fields,
        }

    def puts(self) -> list[dict]:
        return [b for m, _, b in self.requests if m == "PUT"]

    def __enter__(self) -> FakePositionAprsd:
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
