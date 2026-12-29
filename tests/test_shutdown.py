"""Shutdown: the APRS-IS sink and the rigctld launcher must not stall or leak on exit."""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
import threading
import time
from functools import partial
from unittest.mock import MagicMock

import pytest

import rigtop.sinks.aprsis as aprsis_module
from rigtop import cli
from rigtop.config import Config
from rigtop.rigctld_launcher import RigctldLauncher
from rigtop.sinks import tui
from rigtop.sinks.aprsis import AprsIsSink
from rigtop.sinks.tui import RigtopApp


class FakeConn:
    """A scripted APRS-IS socket with Linux semantics: a blocked recv() is woken only by
    shutdown(), never by close() from another thread (Windows wakes it either way)."""

    def __init__(self, *, first_recv_gate: threading.Event | None = None) -> None:
        self._replies = [b"# javAPRSSrvr\r\n", b"# logresp N0CALL-9 verified\r\n"]
        self._woken = threading.Event()
        self.first_recv_gate = first_recv_gate  # holds the login in flight until released
        self.entered = threading.Event()  # set once the first recv() is blocked
        self.exit_gate: threading.Event | None = None  # a slow receiver: waits after waking
        self.shutdown_calls = 0
        self.close_calls = 0

    def settimeout(self, t: float | None) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        pass

    def recv(self, n: int) -> bytes:
        if self.first_recv_gate is not None:
            gate, self.first_recv_gate = self.first_recv_gate, None
            self.entered.set()
            gate.wait(5)
        if self._replies:
            return self._replies.pop(0)
        self._woken.wait(30)
        if self.exit_gate is not None:
            self.exit_gate.wait(5)
        raise OSError("socket shut down")

    def shutdown(self, how: int) -> None:
        self.shutdown_calls += 1
        self._woken.set()

    def close(self) -> None:
        self.close_calls += 1


def _running_sink(conn: FakeConn) -> AprsIsSink:
    s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
    conn._replies.clear()  # an established session: nothing left to read but traffic
    s._sock = conn  # type: ignore[assignment]
    s._connected = True
    s._receiver_thread = threading.Thread(target=s._receiver_loop, daemon=True)
    s._keepalive_thread = threading.Thread(target=s._keepalive_loop, daemon=True)
    s._receiver_thread.start()
    s._keepalive_thread.start()
    return s


class TestAprsIsClose:
    def test_close_wakes_a_receiver_blocked_in_recv_on_linux_semantics(self):
        conn = FakeConn()
        s = _running_sink(conn)
        t0 = time.monotonic()
        s.close()
        assert time.monotonic() - t0 < 2.0  # well under the 3 s join cap
        assert conn.shutdown_calls == 1 and conn.close_calls == 1
        assert s._receiver_thread is not None and not s._receiver_thread.is_alive()
        assert s._keepalive_thread is not None and not s._keepalive_thread.is_alive()
        assert not s.connected

    def test_close_waits_for_a_receiver_that_is_slow_to_exit(self):
        conn = FakeConn()
        conn.exit_gate = threading.Event()
        s = _running_sink(conn)
        threading.Timer(0.3, conn.exit_gate.set).start()
        s.close()
        assert conn.exit_gate.is_set()  # close() did not return before the receiver finished
        assert s._receiver_thread is not None and not s._receiver_thread.is_alive()

    def test_close_twice_is_harmless_and_does_not_touch_the_socket_again(self):
        conn = FakeConn()
        s = _running_sink(conn)
        s.close()
        t0 = time.monotonic()
        s.close()
        assert time.monotonic() - t0 < 1.0
        assert (conn.shutdown_calls, conn.close_calls) == (1, 1)

    def test_close_on_a_real_loopback_socket_returns_promptly(self):
        # Real kernel semantics, not a fake: on Linux CI this fails without shutdown().
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=30)
        peer, _ = server.accept()  # accepted and silent: recv() has nothing to read
        try:
            s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
            s._sock = client
            s._connected = True
            s._receiver_thread = threading.Thread(target=s._receiver_loop, daemon=True)
            s._receiver_thread.start()
            time.sleep(0.2)  # let the receiver block in recv()
            t0 = time.monotonic()
            s.close()
            assert time.monotonic() - t0 < 2.0
            assert not s._receiver_thread.is_alive()
            assert client.fileno() == -1
        finally:
            peer.close()
            server.close()


class TestConnectAfterClose:
    @pytest.fixture
    def install(self, monkeypatch):
        def install(conn: FakeConn) -> list[FakeConn]:
            made: list[FakeConn] = []

            def fake_create_connection(*a, **k):
                made.append(conn)
                return conn

            monkeypatch.setattr(aprsis_module.socket, "create_connection", fake_create_connection)
            return made

        return install

    def test_a_connect_still_in_flight_when_close_runs_publishes_nothing(self, install):
        gate = threading.Event()
        conn = FakeConn(first_recv_gate=gate)
        install(conn)
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        t = threading.Thread(target=s._connect, daemon=True)
        t.start()
        assert conn.entered.wait(2)  # the login is blocked mid-handshake
        s._stop_event.set()  # what close() does first
        gate.set()
        t.join(3)
        assert not t.is_alive()
        assert s._sock is None and not s.connected
        assert conn.close_calls == 1  # the session it opened was closed, not leaked

    def test_connect_does_nothing_once_stopped(self, install):
        made = install(FakeConn())
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        s._stop_event.set()
        s._connect()
        assert made == [] and not s.connected

    def test_start_after_close_connects_again(self, install):
        install(FakeConn())
        s = AprsIsSink(callsign="N0CALL-9", server="x", passcode="1")
        s.start()
        assert s.connected
        s.close()
        assert not s.connected
        install(FakeConn())
        s.start()  # the TUI toggles the sink off and on again
        try:
            assert s.connected
        finally:
            s.close()


class FakeProc:
    pid = 4242

    def __init__(self, *, exits_on_terminate: bool, dies_on_kill: bool = True) -> None:
        self.exits_on_terminate = exits_on_terminate
        self.dies_on_kill = dies_on_kill
        self.killed = False
        self.calls: list[tuple[str, float | None]] = []
        self.stderr = None

    def terminate(self) -> None:
        self.calls.append(("terminate", None))

    def kill(self) -> None:
        self.killed = True
        self.calls.append(("kill", None))

    def wait(self, timeout: float | None = None) -> int:
        self.calls.append(("wait", timeout))
        exits = self.dies_on_kill if self.killed else self.exits_on_terminate
        if exits:
            return 0
        if timeout is None:
            raise AssertionError("unbounded wait on a process that never exits")
        raise subprocess.TimeoutExpired("rigctld", timeout)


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

    def test_gives_rig_close_time_before_killing_then_reaps(self):
        proc = FakeProc(exits_on_terminate=False)
        launcher = _launcher(proc)
        launcher.stop()
        assert proc.calls[0] == ("terminate", None)
        grace = proc.calls[1][1]
        assert proc.calls[1][0] == "wait" and grace is not None
        assert grace >= 5  # rig_close() releases PTT for some PTT types: do not cut it short
        assert proc.calls[2] == ("kill", None)
        assert proc.calls[3][0] == "wait" and proc.calls[3][1] is not None  # reaped, bounded
        assert launcher._proc is None

    def test_a_process_that_ignores_kill_cannot_block_exit(self):
        proc = FakeProc(exits_on_terminate=False, dies_on_kill=False)
        launcher = _launcher(proc)
        launcher.stop()  # must return: the wait after kill is bounded
        assert launcher._proc is None

    def test_stop_without_a_process_is_a_noop(self):
        RigctldLauncher().stop()


class TestRigctldRevive:
    """rigctld crashed: rigtop starts it again, but never one that was stopped on purpose."""

    @pytest.fixture
    def launcher(self, monkeypatch):
        launcher = RigctldLauncher()
        command = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
        monkeypatch.setattr(launcher, "_build_command", lambda: command)
        monkeypatch.setattr(launcher, "start", partial(launcher.start, settle=0.1))
        yield launcher
        launcher.stop()

    def test_only_when_it_has_ended(self, launcher):
        assert not launcher.revive()  # never started
        launcher.start()
        first = launcher._proc
        assert not launcher.revive()
        assert launcher._proc is first
        first.kill()
        first.wait()
        assert launcher.revive()
        assert launcher.running
        launcher.stop()
        assert not launcher.revive()
        assert not launcher.running

    def test_keeps_trying_while_it_cannot_start(self, launcher, monkeypatch):
        launcher.start()
        good = launcher._build_command
        launcher._proc.kill()
        launcher._proc.wait()
        monkeypatch.setattr(launcher, "_build_command", lambda: [sys.executable, "-c", "1/0"])
        monkeypatch.setattr(launcher, "start", partial(RigctldLauncher.start, launcher, 1.5))
        with pytest.raises(RuntimeError, match="exited immediately"):
            launcher.revive()
        monkeypatch.setattr(launcher, "_build_command", good)
        monkeypatch.setattr(launcher, "start", partial(RigctldLauncher.start, launcher, 0.1))
        assert launcher.revive()

    def test_the_rig_connection_starts_it_and_the_tui_tells(self, launcher, monkeypatch):
        monkeypatch.setattr(cli.RigctldSource, "connect", lambda self: None)
        rig = cli._connect_rig(Config(), launcher)
        assert rig.revive == launcher.revive

        for worker in ("_start_conn_refresh", "_start_prop_fetch"):
            monkeypatch.setattr(RigtopApp, worker, lambda self: None)
        sleep = time.sleep
        monkeypatch.setattr(tui._time, "sleep", lambda s: sleep(min(s, 0.01)))
        rig = MagicMock(civ_address=None)
        rig.reconnect.return_value = True

        async def go():
            app = RigtopApp(rig=rig, sinks=[])
            app._do_poll = MagicMock(side_effect=ConnectionError("rigctld is gone"))
            said = []
            app.notify = lambda text, **kw: said.append(kw["title"])
            async with app.run_test() as pilot:
                for _ in range(100):
                    if "rigctld" in said:
                        break
                    await pilot.pause(0.02)
            return said

        assert "rigctld" in asyncio.run(go())
