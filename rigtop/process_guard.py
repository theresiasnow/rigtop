"""Clean up when rigtop does not get to exit normally (Windows).

Closing the terminal window or killing the process ends Python without running ``finally:``
blocks. Two independent measures cover that:

* ``on_console_close`` runs a callback when the console window closes, or at logoff or
  shutdown. Windows allows about 5 s before it ends the process.
* ``kill_with_parent`` puts a child process in a job object that Windows closes together
  with rigtop, so the child cannot outlive it whatever happened (kill, crash, power user).

On other platforms both do nothing: a closed terminal sends SIGHUP to the children as well.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from typing import Any

from loguru import logger

_CTRL_CLOSE_EVENT = 2
_CTRL_LOGOFF_EVENT = 5
_CTRL_SHUTDOWN_EVENT = 6
_CLOSE_EVENTS = frozenset({_CTRL_CLOSE_EVENT, _CTRL_LOGOFF_EVENT, _CTRL_SHUTDOWN_EVENT})

# Kept for the life of the process: Windows would call a collected callback, and closing the
# job handle is what kills the children.
_handlers: list[Any] = []
_job: int | None = None


def handle_console_event(event: int, callback: Callable[[], None]) -> bool:
    """Run *callback* for a close event. Returns True if handled (Windows then ends rigtop)."""
    if event not in _CLOSE_EVENTS:
        return False  # Ctrl+C and Ctrl+Break stay with Python and Textual
    try:
        callback()
    except Exception:
        logger.exception("Cleanup failed while the console was closing")
    return True


def on_console_close(callback: Callable[[], None]) -> bool:
    """Call *callback* (on a thread Windows creates) when the console closes."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    def handler(event: int) -> bool:
        return handle_console_event(event, callback)

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel32.SetConsoleCtrlHandler(handler, True):
        logger.warning("No cleanup on console close: {}", ctypes.WinError(ctypes.get_last_error()))
        return False
    _handlers.append(handler)
    return True


def kill_with_parent(proc: subprocess.Popen) -> bool:
    """Make Windows end *proc* when rigtop ends. Never raises: rigtop works without it."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    global _job
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    try:
        if _job is None:
            _job = _create_kill_on_close_job()
        if not kernel32.AssignProcessToJobObject(_job, int(proc._handle)):  # type: ignore[attr-defined]
            raise ctypes.WinError(ctypes.get_last_error())
    except OSError as e:
        logger.warning("Process {} may outlive rigtop if rigtop is killed: {}", proc.pid, e)
        return False
    return True


def _create_kill_on_close_job() -> int:
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    extended_limit_information = 9
    kill_on_job_close = 0x2000

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = kill_on_job_close
    if not kernel32.SetInformationJobObject(
        job, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
    ):
        error = ctypes.WinError(ctypes.get_last_error())
        kernel32.CloseHandle(job)
        raise error
    return job
