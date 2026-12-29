"""Launch and manage Graywolf, the alternative to Direwolf (``[modem] use = "graywolf"``).

Graywolf keeps its settings in a database that is edited in its own web page. RigTop only picks
which database it runs with, so it can turn off neither beacons nor PTT by itself: where that is
needed it runs ``receive_config``, or does not run Graywolf at all.
"""

from __future__ import annotations

import re
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from loguru import logger

from rigtop.direwolf_launcher import DirewolfLauncher

RECEIVE = "receive"  # the profile that runs receive_config

_STOP_SECONDS = 5.0  # a clean stop takes well under a second
_LOG_RE = re.compile(r'^time=\S+ level=(\w+) msg=(?:"((?:[^"\\]|\\.)*)"|(\S+))(.*)$')


def port_open(host: str, port: int) -> bool:
    """True if something accepts connections there."""
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def short_log_line(line: str) -> str:
    """Graywolf's log line without the time (the log pane has its own) and the usual INFO."""
    m = _LOG_RE.match(line)
    if m is None:
        return line
    text = (m[2] if m[2] is not None else m[3]) + m[4]
    return text if m[1] == "INFO" else f"{m[1]}: {text}"


class GraywolfLauncher(DirewolfLauncher):
    """Same use as ``DirewolfLauncher``; a profile is a Graywolf database."""

    label = "Graywolf"
    needs_receive_config = True

    def __init__(
        self,
        *,
        install_path: str,
        source_configs: dict[str, Path] | None = None,
        stderr_callback: Callable[[str], None] | None = None,
        extra_args: list[str] | None = None,
        kiss_host: str = "127.0.0.1",
        kiss_port: int = 8001,
    ) -> None:
        super().__init__(
            install_path=install_path,
            source_configs=source_configs,
            stderr_callback=stderr_callback,
            extra_args=extra_args,
            kiss_port=kiss_port,
        )
        self._kiss_host = kiss_host

    def _find_exe(self) -> str:
        for name in ("graywolf.exe", "graywolf"):
            candidate = self.install_path / name
            if candidate.is_file():
                return str(candidate)
        raise FileNotFoundError(
            f"graywolf not found in {self.install_path}. Check [graywolf] install_path."
        )

    def _build_command(self) -> list[str]:
        if self._active_config is None:
            raise RuntimeError("No config set: use :aprs on or :packet on first.")
        timeout = f"{_STOP_SECONDS - 1:.0f}s"
        return [
            self._find_exe(),
            *("-config", str(self._active_config), "-shutdown-timeout", timeout),
            *self.extra_args,
        ]

    def source_config(self, profile: str) -> Path:
        src = self.source_configs.get(profile)
        if src is None:
            raise FileNotFoundError(
                f"No Graywolf database for '{profile}': set {profile}_config in [graywolf]"
            )
        return src

    def switch_config(
        self, profile: str, beacon_enabled: bool = True, *, receive_only: bool = False
    ) -> None:
        """Choose the database for *profile*, and restart Graywolf if it is running.

        Without beacons only ``receive_config`` will do. For anything else Graywolf is stopped
        and ``RuntimeError`` says why.
        """
        if receive_only:
            profile = RECEIVE
        was_running = self.running
        if was_running:
            self.stop()
        src = self.source_config(profile)
        if not src.is_file():  # Graywolf would create an empty one
            raise FileNotFoundError(f"Graywolf database not found: {src}")
        if not beacon_enabled and src != self.source_configs.get(RECEIVE):
            raise RuntimeError(
                "Graywolf is not running: beacons are off, and rigtop cannot turn off those set up "
                "in Graywolf. Use :beacon on, then :dw aprs, or set receive_config"
            )
        self._active_config, self._active_profile = src, profile
        if was_running:
            self.start()

    def start(self, settle: float = 2.0) -> None:
        deadline = time.monotonic() + 1.5  # our own, just stopped, may still be closing
        while port_open(self._kiss_host, self.kiss_port):
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"Port {self.kiss_port} is already in use, perhaps by a Graywolf started "
                    f"outside rigtop. No second one is started"
                )
            time.sleep(0.1)
        cmd = self._build_command()
        logger.info("Starting Graywolf: {}", " ".join(cmd))
        self._start_pipe(cmd, settle)

    def _popen_kwargs(self) -> dict:
        # In rigtop's own console but in its own group: that is what lets stop() send Ctrl+Break,
        # the only clean way to end it on Windows. (It ignores Ctrl+C from a pseudo console.)
        kwargs: dict = {"stdin": subprocess.DEVNULL}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return kwargs

    def _emit(self, line: str) -> None:
        super()._emit(short_log_line(line))

    def stop(self) -> None:
        """Ask Graywolf to shut down, so that it releases PTT; end it if it does not."""
        proc = self._proc
        if proc is None:
            return
        logger.info("Stopping Graywolf (pid {})", proc.pid)
        try:
            if sys.platform == "win32":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.terminate()
        except OSError as e:
            logger.warning("Graywolf cannot be asked to stop: {}", e)
            proc.kill()
        try:
            proc.wait(timeout=_STOP_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("Graywolf did not stop when asked, ending it: check PTT")
            proc.kill()
            proc.wait(timeout=_STOP_SECONDS)  # its modem process ends with it
        self._proc = None
