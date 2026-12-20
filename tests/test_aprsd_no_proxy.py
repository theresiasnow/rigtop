"""aprsd requests carry the bearer token (and, for the rig fix, coordinates): they must never go
through an HTTP proxy, whatever the environment or the Windows registry says."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime

import pytest

import rigtop.sources.aprsd as aprsd_module
from rigtop.sources.aprsd import fetch_info, request_json
from rigtop.sources.aprsd_position import put_selection
from rigtop.sources.aprsd_rigfix import iso_utc, post_position
from tests.fake_aprsd_position import LAT, LON, TOKEN, FakePositionAprsd


class Listener:
    """A loopback TCP listener that counts connections: the 'proxy' nothing may reach."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.05)
        self.connections = 0
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        while not self._done.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self._done.set()
        self._thread.join(2.0)
        self.sock.close()


@pytest.fixture
def proxy(monkeypatch):
    listener = Listener()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, listener.url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    # The default proxy handler reads the environment when the opener is built, so build it now.
    monkeypatch.setattr(aprsd_module, "_OPENER", aprsd_module._build_opener())
    yield listener
    listener.close()


def test_the_environment_proxy_is_what_a_default_opener_would_use(monkeypatch):
    """Guard for the test itself: with a default opener the proxy WOULD be hit."""
    import urllib.request

    listener = Listener()
    try:
        monkeypatch.setenv("HTTP_PROXY", listener.url)
        monkeypatch.setenv("http_proxy", listener.url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        opener = urllib.request.build_opener()
        with pytest.raises(OSError):  # the listener closes the connection without an answer
            opener.open("http://127.0.0.1:9/v1", timeout=2)
        assert listener.connections == 1
    finally:
        listener.close()


def test_get_post_and_put_bypass_the_proxy_and_reach_aprsd(proxy):
    with FakePositionAprsd() as srv:
        info = fetch_info(srv.url, TOKEN, needed=None)
        post_position(srv.url, TOKEN, _body())
        reply = request_json("GET", srv.url, TOKEN, "/v1/position")
        result, _ = put_selection(srv.url, TOKEN, {"mode": "auto"})
        assert "position" in info.capabilities
        assert isinstance(reply, dict)
        assert result.ok
        assert [(m, p) for m, p, _ in srv.requests] == [
            ("GET", "/v1"),
            ("POST", "/v1/position"),
            ("GET", "/v1/position"),
            ("PUT", "/v1/position/selection"),
        ]
    assert proxy.connections == 0


def _body() -> dict:
    return {
        "lat": LAT,
        "lon": LON,
        "time": iso_utc(datetime.now(UTC)),
        "source": "ic705",
        "kind": "local",
    }
