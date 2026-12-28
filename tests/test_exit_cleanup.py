"""However rigtop ends, rigctld must not outlive it and the transmitter must not stay keyed."""

from __future__ import annotations

import subprocess
import sys
import threading
from types import SimpleNamespace

import psutil
import pytest

import rigtop.cli as cli
import rigtop.process_guard as process_guard
import rigtop.sinks.tui as tui_module

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")

# Starts a stand-in child through the real launcher, prints both PIDs, then hangs.
PARENT = """
import os, sys, time
from rigtop.direwolf_launcher import DirewolfLauncher
from rigtop.rigctld_launcher import RigctldLauncher

SLEEPER = [sys._base_executable, "-c", "import time; time.sleep(60)"]
if sys.argv[1] == "rigctld":
    RigctldLauncher._build_command = lambda self: SLEEPER
    launcher = RigctldLauncher(stderr_callback=lambda line: None)
    launcher.start(settle=0)
else:
    launcher = DirewolfLauncher(install_path=sys.argv[2])
    launcher._start_pipe(SLEEPER, 0)
print(os.getpid(), launcher._proc.pid, flush=True)
time.sleep(60)
"""


# Runs the real TUI headless with its real background workers and quits it after a second.
QUIT = """
import sys, time
import rigtop.sinks.tui as tui

fetched = []
def fetch():
    fetched.append(1)
    if sys.argv[1] == "fetching":
        time.sleep(60)  # a slow server: the user quits while the request is in flight
tui._fetch_propagation = fetch

app = tui.RigtopApp(rig=None, sinks=[])
app.call_later(lambda: app.set_timer(1.0, app.action_quit))
app.run(headless=True)
print("cleanup reached", len(fetched), flush=True)
"""


class Recorder:
    """Stands in for the rig, launchers and sinks; writes every call to one shared list."""

    tui = False

    def __init__(self, calls: list, name: str, *, fails: tuple[str, ...] = ()) -> None:
        self._calls, self._name, self._fails = calls, name, fails

    def _record(self, what: str) -> None:
        self._calls.append(f"{self._name}.{what}")
        if what in self._fails:
            raise OSError(f"{self._name} {what} failed")

    def close(self) -> None:
        self._record("close")

    def stop(self, **kwargs) -> None:
        self._record("stop")

    def set_ptt(self, on: bool) -> bool:
        self._record("ptt_on" if on else "ptt_off")
        return True


@windows_only
@pytest.mark.parametrize("which", ["rigctld", "direwolf"])
def test_the_child_dies_when_rigtop_is_killed(which, tmp_path):
    parent = subprocess.Popen(
        [sys.executable, "-c", PARENT, which, str(tmp_path)], stdout=subprocess.PIPE, text=True
    )
    child = None
    try:
        assert parent.stdout is not None
        rigtop_pid, child_pid = map(int, parent.stdout.readline().split())
        child = psutil.Process(child_pid)
        assert child.is_running()
        psutil.Process(rigtop_pid).kill()  # no finally:, no atexit, like a closed terminal
        child.wait(timeout=10)  # raises TimeoutExpired if it was left behind
    finally:
        if child is not None and child.is_running():
            child.kill()
        parent.kill()
        parent.wait(timeout=10)
        parent.stdout.close()


@pytest.mark.parametrize("propagation", ["idle", "fetching"])
def test_quitting_the_tui_reaches_the_cleanup_and_ends_promptly(propagation):
    # A worker that ignores the exit holds App.run() for 300 s and the interpreter for longer.
    done = subprocess.run(
        [sys.executable, "-c", QUIT, propagation],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[-3:] == ["cleanup", "reached", "1"]


class TestShutdown:
    def test_ptt_is_released_before_the_rig_connection_and_rigctld_go_away(self):
        calls: list[str] = []
        cli._shutdown(
            cli.AppResources(rig=Recorder(calls, "rig"), launcher=Recorder(calls, "rigctld"))
        )
        assert calls == ["rig.ptt_off", "rig.close", "rigctld.stop"]

    def test_nothing_is_printed_until_the_radio_is_safe(self, monkeypatch):
        # A console with text selected blocks every write until the selection is cleared.
        calls: list[str] = []
        monkeypatch.setattr(cli._console, "print", lambda *a, **k: calls.append("print"))
        cli._shutdown(
            cli.AppResources(
                rig=Recorder(calls, "rig"),
                dw_client=Recorder(calls, "kiss"),
                dw_launcher=Recorder(calls, "direwolf"),
                launcher=Recorder(calls, "rigctld"),
            )
        )
        safe = ["kiss.close", "direwolf.stop", "rig.ptt_off", "rig.close", "rigctld.stop"]
        assert calls[: len(safe)] == safe
        assert "print" in calls

    def test_direwolf_is_stopped_before_ptt_is_released(self):
        # Direwolf can key through our rigctld: stopped mid-packet after the release, it
        # would leave the transmitter on.
        calls: list[str] = []
        cli._shutdown(
            cli.AppResources(
                rig=Recorder(calls, "rig"),
                dw_launcher=Recorder(calls, "direwolf"),
                launcher=Recorder(calls, "rigctld"),
            )
        )
        assert calls == ["direwolf.stop", "rig.ptt_off", "rig.close", "rigctld.stop"]

    def test_ptt_is_left_alone_when_someone_else_runs_rigctld(self):
        # A shared rigctld keeps serving e.g. WSJT-X, which may be mid-transmission.
        calls: list[str] = []
        cli._shutdown(cli.AppResources(rig=Recorder(calls, "rig"), launcher=None))
        assert calls == ["rig.close"]

    def test_one_failing_step_does_not_skip_the_others(self):
        calls: list[str] = []
        cli._shutdown(
            cli.AppResources(
                rig=Recorder(calls, "rig", fails=("ptt_off", "close")),
                aprsd_inbox=Recorder(calls, "aprsd", fails=("stop",)),
                dw_client=Recorder(calls, "kiss", fails=("close",)),
                dw_launcher=Recorder(calls, "direwolf", fails=("stop",)),
                launcher=Recorder(calls, "rigctld", fails=("stop",)),
                gps_fallback=Recorder(calls, "gps", fails=("close",)),
                sinks=[Recorder(calls, "sink1", fails=("close",)), Recorder(calls, "sink2")],
            )
        )
        assert calls == [
            "kiss.close",
            "direwolf.stop",
            "rig.ptt_off",
            "rig.close",
            "rigctld.stop",
            "aprsd.stop",
            "gps.close",
            "sink1.close",
            "sink2.close",
        ]

    def test_a_dead_console_does_not_stop_the_cleanup(self, monkeypatch):
        def broken(*args, **kwargs):
            raise OSError("the console is gone")

        monkeypatch.setattr(cli._console, "print", broken)
        calls: list[str] = []
        cli._shutdown(
            cli.AppResources(rig=Recorder(calls, "rig"), launcher=Recorder(calls, "rigctld"))
        )
        assert calls == ["rig.ptt_off", "rig.close", "rigctld.stop"]


class TestShutdownOnce:
    def test_a_second_caller_waits_for_the_first_and_does_not_repeat_it(self, monkeypatch):
        entered, release, second_done = threading.Event(), threading.Event(), threading.Event()
        runs: list[int] = []

        def slow_shutdown(res):
            runs.append(1)
            entered.set()
            assert release.wait(5)

        monkeypatch.setattr(cli, "_shutdown", slow_shutdown)
        once = cli.ShutdownOnce(cli.AppResources(rig=None))
        first = threading.Thread(target=once, daemon=True)
        first.start()
        assert entered.wait(5)
        second = threading.Thread(target=lambda: (once(), second_done.set()), daemon=True)
        second.start()
        assert not second_done.wait(0.2)  # returning early would let the process exit mid-cleanup
        release.set()
        assert second_done.wait(5)
        first.join(5)
        assert runs == [1]


class TestConsoleClose:
    @pytest.mark.parametrize("event", [2, 5, 6], ids=["close", "logoff", "shutdown"])
    def test_closing_the_console_runs_the_callback(self, event):
        calls: list[str] = []
        assert process_guard.handle_console_event(event, lambda: calls.append("x")) is True
        assert calls == ["x"]

    @pytest.mark.parametrize("event", [0, 1], ids=["ctrl-c", "ctrl-break"])
    def test_ctrl_c_is_left_to_python(self, event):
        calls: list[str] = []
        assert process_guard.handle_console_event(event, lambda: calls.append("x")) is False
        assert calls == []

    def test_a_failing_callback_does_not_escape_into_windows(self):
        def boom():
            raise RuntimeError("boom")

        assert process_guard.handle_console_event(2, boom) is True

    @windows_only
    def test_windows_accepts_the_handler(self):
        assert process_guard.on_console_close(lambda: None) is True

    def test_main_releases_everything_once_when_the_window_closes(self, monkeypatch, tmp_path):
        """The close event arrives while the app runs; the finally: block then adds nothing."""
        calls: list[str] = []
        registered: list = []

        class FakeApp:
            def __init__(self, **kwargs) -> None:
                pass

            def run(self, **kwargs) -> None:
                (on_close,) = registered
                on_close()
                calls.append("app ended")

        config = tmp_path / "rigtop.toml"
        config.write_text('[rig]\nname = "x"\n', encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("sys.argv", ["rigtop", "-c", str(config)])
        monkeypatch.setattr(cli, "force_utf8_output", lambda: None)
        monkeypatch.setattr(cli, "_setup_logging", lambda cfg: None)
        monkeypatch.setattr(cli, "_preload_zones", lambda: None)
        monkeypatch.setattr(cli, "_apply_qsy", lambda cfg, rig: None)
        monkeypatch.setattr(
            cli, "_start_rigctld", lambda cfg: (Recorder(calls, "rigctld"), SimpleNamespace())
        )
        monkeypatch.setattr(cli, "_connect_rig", lambda cfg, launcher: Recorder(calls, "rig"))
        monkeypatch.setattr(cli, "on_console_close", registered.append)
        monkeypatch.setattr(tui_module, "RigtopApp", FakeApp)
        cli.main()
        assert calls == ["rig.ptt_off", "rig.close", "rigctld.stop", "app ended"]
