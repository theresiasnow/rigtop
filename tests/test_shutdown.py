"""Shutdown: the APRS-IS sink and the rigctld launcher must not stall exit."""

from __future__ import annotations

import subprocess
import threading
import time

from rigtop.rigctld_launcher import RigctldLauncher
from rigtop.sinks.aprsis import AprsIsSink


class BlockingSock:
    """recv() blocks until close(), like a quiet APRS-IS socket with a long timeout."""

    def __init__(self) -> None:
        self._closed = threading.Event()
        self.close_calls = 0

    def recv(self, n: int) -> bytes:
        self._closed.wait(30)
        time.sleep(0.3)  # a receiver that takes a moment to notice; only a join waits for it
        raise OSError("socket closed")

    def sendall(self, data: bytes) -> None:
        pass

    def close(self) -> None:
        self.close_calls += 1
        self._closed.set()


class TestAprsIsClose:
    def _running_sink(self) -> tuple[AprsIsSink, BlockingSock]:
        sock = BlockingSock()
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        s._sock = sock
        s._connected = True
        s._receiver_thread = threading.Thread(target=s._receiver_loop, daemon=True)
        s._keepalive_thread = threading.Thread(target=s._keepalive_loop, daemon=True)
        s._receiver_thread.start()
        s._keepalive_thread.start()
        return s, sock

    def test_close_returns_promptly_while_the_receiver_is_blocked_in_recv(self):
        s, sock = self._running_sink()
        t0 = time.monotonic()
        s.close()
        assert time.monotonic() - t0 < 2.0
        assert sock.close_calls == 1
        assert s._receiver_thread is not None and not s._receiver_thread.is_alive()
        assert s._keepalive_thread is not None and not s._keepalive_thread.is_alive()
        assert not s.connected

    def test_close_twice_is_harmless(self):
        s, _ = self._running_sink()
        s.close()
        s.close()


class FakeProc:
    pid = 4242

    def __init__(self, exits_on_terminate: bool) -> None:
        self.exits_on_terminate = exits_on_terminate
        self.calls: list[tuple[str, float | None]] = []
        self.stderr = None

    def terminate(self) -> None:
        self.calls.append(("terminate", None))

    def kill(self) -> None:
        self.calls.append(("kill", None))

    def wait(self, timeout: float | None = None) -> int:
        self.calls.append(("wait", timeout))
        if timeout is not None and not self.exits_on_terminate:
            raise subprocess.TimeoutExpired("rigctld", timeout)
        return 0


def _launcher(proc: FakeProc) -> RigctldLauncher:
    launcher = RigctldLauncher()
    launcher._proc = proc  # type: ignore[assignment]
    return launcher


class TestRigctldStop:
    def test_clean_exit_does_not_kill(self):
        proc = FakeProc(exits_on_terminate=True)
        launcher = _launcher(proc)
        launcher.stop()
        assert [c[0] for c in proc.calls] == ["terminate", "wait"]
        assert launcher._proc is None

    def test_waits_at_most_two_seconds_then_kills_and_reaps(self):
        proc = FakeProc(exits_on_terminate=False)
        launcher = _launcher(proc)
        launcher.stop()
        assert proc.calls[0] == ("terminate", None)
        assert proc.calls[1][0] == "wait" and proc.calls[1][1] is not None
        assert proc.calls[1][1] <= 2
        assert proc.calls[2] == ("kill", None)
        assert proc.calls[3] == ("wait", None)  # reaped after the kill
        assert launcher._proc is None

    def test_stop_without_a_process_is_a_noop(self):
        RigctldLauncher().stop()
