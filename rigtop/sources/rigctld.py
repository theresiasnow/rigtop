"""GPS source: IC-705 (and other rigs) via Hamlib rigctld."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import psutil
from loguru import logger

from rigtop.sources import GpsSource, Position, icom_civ, icom_gps, register_source
from rigtop.sources.icom_civ import IcomFilter

#: Meter levels available during TX
#: Friendly display names for well-known CAT client executables.
_CLIENT_ALIASES: dict[str, str] = {
    "L4ONG": "Log4OM",
    "Log4OM2": "Log4OM",
    "HRD": "HRD",
    "Ham Radio Deluxe": "HRD",
    "wsjtx": "WSJT-X",
    "jtdx": "JTDX",
    "js8call": "JS8Call",
    "flrig": "flrig",
    "omnirig": "OmniRig",
    "OmniRig": "OmniRig",
}

TX_METERS = ["ALC", "SWR", "RFPOWER_METER", "COMP_METER", "ID_METER", "VD_METER"]
#: Meter levels available during RX
RX_METERS = ["STRENGTH"]

#: Upper bound for one rigctld reply; anything longer means a desynced/garbage stream.
MAX_REPLY_BYTES = 64 * 1024
#: Only this many trailing bytes are inspected to decide whether a reply is complete.
_REPLY_TAIL_BYTES = 256

#: IC-705 GPS: a GPS time that stands still this long (seconds) is a lost lock, not a fix.
GPS_TIME_STUCK = 10.0
#: After this many polls without a GPS reply, leave the rig alone for GPS_RETRY seconds: each
#: unanswered question holds up the poll loop (and the PTT watchdog) for up to a timeout.
GPS_MISSES = 3
GPS_RETRY = 60.0
#: Seconds for the rest of a radio's answer to arrive before the buffer is emptied.
CIV_SETTLE = 0.05
_gps_clock = time.monotonic


_CLOCK_RE = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):-?[\d.]+([+-])(\d\d):(\d\d)$", re.MULTILINE
)
#: Hamlib's "not implemented" and "not available": asking again will not help.
_RPRT_UNSUPPORTED = frozenset({-4, -11})


class ClockUnsupportedError(Exception):
    """Hamlib cannot reach a clock in this radio."""


def optional_read(fn: Callable[..., Any], *args: Any, default: Any = None) -> Any:
    """Call ``fn(*args)``; return *default* if the rig does not answer in time.

    Only ``TimeoutError`` is swallowed.  ``ConnectionError`` and other ``OSError``
    subclasses propagate so a dead link still aborts the poll cycle.
    """
    try:
        return fn(*args)
    except TimeoutError:
        logger.debug("rigctld optional read {} timed out", getattr(fn, "__name__", fn))
        return default


@register_source("rigctld")
class RigctldSource(GpsSource):
    """Read GPS position from a rig via rigctld TCP protocol."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4532,
        timeout: float = 5.0,
        *,
        ic705: bool = False,
        civ_address: int | None = None,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        # One command in flight at a time: the poll worker and UI callbacks share
        # this socket, and interleaved request/reply pairs would be mismatched.
        self._lock = threading.RLock()
        # True once connect() succeeded and until close(); a dropped (desynced)
        # socket is transparently re-opened by the next command.
        self._want_connected = False
        # Hamlib's rigctld sends no reply at all to get_position on rigs without
        # position support; after the first timeout we stop asking.
        self._position_supported = True
        self._ic705 = ic705  # read the position with the rig's own CI-V command instead
        #: Set for an Icom radio whose FIL1-3 can be read and chosen (see icom_civ).
        self.civ_address = civ_address
        self._civ_echo = False  # the radio repeats our CI-V frames (CI-V USB Echo Back)
        #: Starts our own rigctld again if it has stopped; True if it did.
        self.revive: Callable[[], bool] | None = None
        self._reset_gps()

    def _reset_gps(self) -> None:
        self._gps_misses = 0
        self._gps_retry_at = 0.0
        self._gps_utc: datetime | None = None
        self._gps_utc_since = 0.0

    def _open(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect((self.host, self.port))
        except OSError:
            sock.close()
            raise
        self._sock = sock

    def _drop(self) -> None:
        """Discard the socket without disabling auto-reconnect (stream may be desynced)."""
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def connect(self) -> None:
        logger.info("Connecting to rigctld at {}:{}", self.host, self.port)
        with self._lock:
            self._drop()
            self._open()
            self._want_connected = True
            self._position_supported = True
            self._reset_gps()
        logger.info("Connected to rigctld")

    def close(self) -> None:
        with self._lock:
            self._want_connected = False
            self._drop()

    def reconnect(self) -> bool:
        """Close and re-establish the TCP connection to rigctld.

        True if rigctld itself had stopped and was started again.
        """
        revived = False
        if self._want_connected and self.revive is not None:
            try:
                revived = self.revive()  # outside the lock: it takes about a second
            except RuntimeError as e:
                raise ConnectionError(str(e)) from e
        with self._lock:
            if not self._want_connected:
                raise ConnectionError("rigctld connection was closed")
            logger.info("Reconnecting to rigctld at {}:{}…", self.host, self.port)
            self._drop()
            self._open()
            self._position_supported = True
            self._reset_gps()
        logger.info("Reconnected")
        return revived

    @staticmethod
    def _reply_complete(buf: bytes, extended: bool) -> bool:
        """True once *buf* holds a whole reply.

        Extended-protocol replies (``+`` prefix) span several lines and end with a
        ``RPRT <n>`` line; plain replies are a single newline-terminated line.
        """
        if not buf.endswith(b"\n"):
            return False
        if not extended:
            return True
        tail = buf[-_REPLY_TAIL_BYTES:].rstrip(b"\r\n")
        last = tail.rsplit(b"\n", 1)[-1]
        return last.startswith(b"RPRT ")

    def _send_command(self, cmd: str, *, extended: bool = True) -> str:
        """Send *cmd* and return the complete reply.

        Serialized across threads.  Raises ``ConnectionError`` if the link is down or
        closes mid-reply and ``TimeoutError`` if the reply is not complete within
        ``self.timeout``; in both cases the socket is dropped so a late reply can never
        be read as the answer to the next command.
        """
        with self._lock:
            if self._sock is None:
                if not self._want_connected:
                    raise ConnectionError("Not connected to rigctld")
                self._open()
            sock = self._sock
            assert sock is not None
            logger.debug("TX: {}", cmd)
            payload = (cmd + "\n").encode()
            try:
                sock.sendall(payload)
            except OSError:
                # Nothing was delivered on a dead socket; re-open and retry once.
                self._drop()
                self._open()
                sock = self._sock
                assert sock is not None
                sock.sendall(payload)

            deadline = time.monotonic() + self.timeout
            buf = b""
            while not self._reply_complete(buf, extended):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._drop()
                    logger.warning("rigctld reply timed out for {!r}", cmd)
                    raise TimeoutError(f"rigctld did not complete reply to {cmd!r}")
                sock.settimeout(remaining)
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    continue  # loop re-checks the deadline and raises
                except OSError as e:
                    self._drop()
                    logger.warning("rigctld connection lost during recv: {}", e)
                    raise ConnectionError(f"rigctld connection lost: {e}") from e
                if not chunk:
                    self._drop()
                    logger.warning("rigctld closed the connection mid-reply")
                    raise ConnectionError("rigctld closed the connection")
                buf += chunk
                if len(buf) > MAX_REPLY_BYTES:
                    self._drop()
                    logger.warning("rigctld reply to {!r} exceeded {} bytes", cmd, MAX_REPLY_BYTES)
                    raise ConnectionError("rigctld reply too large")
            decoded = buf.decode(errors="replace").strip()
            logger.debug("RX: {}", decoded)
            return decoded

    @staticmethod
    def _rprt(resp: str) -> int | None:
        """Return the RPRT status code from an extended reply, or None if absent."""
        for line in reversed(resp.splitlines()):
            line = line.strip()
            if line.startswith("RPRT "):
                try:
                    return int(line[5:])
                except ValueError:
                    return None
        return None

    def _command_ok(self, cmd: str) -> bool:
        """Run a set-style command; True only on ``RPRT 0``.  Never raises on I/O errors."""
        try:
            return self._rprt(self._send_command(cmd)) == 0
        except OSError as e:
            logger.warning("rigctld command {!r} failed: {}", cmd, e)
            return False

    def _ic705_position(self) -> Position | None:
        """The IC-705's own fix. None without a lock or an answer; a lost link still raises."""
        now = _gps_clock()
        if now < self._gps_retry_at:
            return None
        data = None
        try:
            size = len(icom_gps.READ_POSITION) + icom_gps.LENGTH
            data = icom_gps.reply_data(
                self._ask_radio(icom_gps.ADDRESS, icom_gps.READ_POSITION, size)
            )
        except TimeoutError:
            self._gps_misses = GPS_MISSES
        if data is None:
            self._gps_misses += 1
            if self._gps_misses >= GPS_MISSES:
                self._gps_misses = 0
                self._gps_retry_at = now + GPS_RETRY
                logger.warning(
                    "No GPS reply from the IC-705, asking again in {:.0f} s. Check that "
                    "the CI-V address is A4h",
                    GPS_RETRY,
                )
            return None
        self._gps_misses = 0
        fix = icom_gps.decode(data)
        if fix is None:
            return None
        if fix.utc != self._gps_utc:
            self._gps_utc, self._gps_utc_since = fix.utc, now
        elif now - self._gps_utc_since > GPS_TIME_STUCK:
            return None
        return Position(fix.lat, fix.lon, alt=fix.alt)

    def get_position(self) -> Position | None:
        if self._ic705:
            return self._ic705_position()
        if not self._position_supported:
            return None
        try:
            resp = self._send_command("+\\get_position")
        except TimeoutError:
            self._position_supported = False
            logger.info("rigctld does not answer get_position; not asking again")
            return None
        lines = resp.splitlines()
        lat = None
        lon = None
        alt = None
        for line in lines:
            line = line.strip()
            if line.startswith("Latitude:"):
                try:
                    lat = float(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("Longitude:"):
                try:
                    lon = float(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
            elif line.startswith("Altitude:"):
                try:
                    alt = float(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
        # Fallback: simple two-line response (lat\nlon)
        if lat is None and lon is None and len(lines) >= 2:
            try:
                lat = float(lines[0])
                lon = float(lines[1])
            except ValueError:
                return None
        if lat is not None and lon is not None:
            return Position(lat, lon, alt=alt)
        return None

    def get_frequency(self) -> str | None:
        resp = self._send_command("+\\get_freq")
        for line in resp.splitlines():
            line = line.strip()
            if line.startswith("Frequency:"):
                return line.split(":", 1)[1].strip()
        lines = resp.splitlines()
        if lines:
            try:
                float(lines[0])
                return lines[0].strip()
            except ValueError:
                pass
        return None

    def get_mode_and_passband(self) -> tuple[str | None, int | None]:
        """Return (mode, passband_hz).  Passband is 0 when 'normal'."""
        resp = self._send_command("+\\get_mode")
        lines = resp.splitlines()
        mode: str | None = None
        passband: int | None = None
        for line in lines:
            line = line.strip()
            if line.startswith("Mode:"):
                mode = line.split(":", 1)[1].strip()
            elif line.startswith("Passband:"):
                try:
                    passband = int(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
        # Fallback: two-line response  mode\npassband
        if mode is None and len(lines) >= 1:
            mode = lines[0].strip() or None
        if passband is None and len(lines) >= 2:
            try:
                passband = int(lines[1].strip())
            except ValueError:
                pass
        return mode, passband

    def get_mode(self) -> str | None:
        mode, _ = self.get_mode_and_passband()
        return mode

    def get_ptt(self) -> bool | None:
        """Return True if transmitting, False if receiving, None on error."""
        resp = self._send_command("+\\get_ptt")
        for line in resp.splitlines():
            line = line.strip()
            if line.startswith("PTT:"):
                return line.split(":", 1)[1].strip() != "0"
            # Plain numeric response
            try:
                return int(line) != 0
            except ValueError:
                continue
        return None

    def get_level(self, level: str) -> float | None:
        """Read a single rig level value, e.g. 'ALC', 'SWR', 'STRENGTH'."""
        resp = self._send_command(f"+\\get_level {level}")
        for line in resp.splitlines():
            line = line.strip()
            if line.startswith("Level Value:"):
                try:
                    return float(line.split(":", 1)[1].strip())
                except ValueError:
                    return None
        # Fallback: plain numeric response
        for line in resp.splitlines():
            line = line.strip()
            if not line or line.startswith("RPRT"):
                continue
            try:
                return float(line)
            except ValueError:
                continue
        return None

    def get_strength(self) -> float | None:
        """Read signal strength, trying STRENGTH then RAWSTR (hamlib alias)."""
        val = self.get_level("STRENGTH")
        if val is None:
            val = self.get_level("RAWSTR")
        return val

    def get_meters(self, levels: list[str] | None = None) -> dict[str, float]:
        """Read multiple rig levels. Returns {name: value} for successful reads."""
        if levels is None:
            levels = TX_METERS + RX_METERS
        result: dict[str, float] = {}
        for lvl in levels:
            val = optional_read(self.get_level, lvl)
            if val is not None:
                result[lvl] = val
        return result

    def set_level(self, level: str, value: float) -> bool:
        """Set a rig level (e.g. 'AF', 'RF', 'SQL', 'ATT'). Returns True on success."""
        return self._command_ok(f"+L {level} {value}")

    def set_mode(self, mode: str, passband: int = 0) -> bool:
        """Set rig mode (e.g. FM, USB, LSB, CW). Returns True on success."""
        return self._command_ok(f"+M {mode} {passband}")

    def set_freq(self, freq_hz: int) -> bool:
        """Set rig frequency in Hz. Returns True on success."""
        return self._command_ok(f"+F {freq_hz}")

    def set_ptt(self, on: bool) -> bool:
        """Set PTT state. *on*=True → TX, *on*=False → RX. Returns True on success."""
        return self._command_ok(f"+T {1 if on else 0}")

    def get_func(self, func: str) -> bool | None:
        """Read a rig function (e.g. 'NB', 'NR'). Returns True/False/None on error."""
        resp = self._send_command(f"+\\get_func {func}")
        for line in resp.splitlines():
            line = line.strip()
            if line.startswith("Status:"):
                return line.split(":", 1)[1].strip() != "0"
            try:
                return int(line) != 0
            except ValueError:
                continue
        return None

    def set_func(self, func: str, on: bool) -> bool:
        """Set a rig function on or off (e.g. 'NB', 'NR'). Returns True on success."""
        return self._command_ok(f"+U {func} {1 if on else 0}")

    def _ask_radio(self, address: int, body: bytes, size: int) -> bytes | None:
        """Send one CI-V frame to an Icom radio; the *size* bytes it answers, or None.

        A shorter "accepted" or "refused" is returned too.
        """
        tries = 2  # another frame (the dial was turned) can come first: ask once more
        with self._lock:
            while tries:
                tries -= 1
                resp = self._send_command(
                    icom_civ.question(address, body, size if self._civ_echo else None)
                )
                if self._rprt(resp) != 0:
                    self._civ_echo = False  # it may have been switched off: find out again
                    return None
                found = icom_civ.answer(resp, address, body)
                if found in (icom_civ.ACCEPTED, icom_civ.REFUSED):
                    return found
                if found is not None and len(found) == size and found.startswith(body[:2]):
                    return found
                if not self._civ_echo and icom_civ.is_echo(resp, address, body):
                    self._civ_echo = True
                    tries += 1
                # The answer is still on its way, and send_raw would take it for the next one.
                # Hamlib empties the buffer before a command of its own.
                time.sleep(CIV_SETTLE)
                self._send_command("+l STRENGTH")
        return None

    def _civ(self, command: bytes, *, size: int = 0, data: bytes = b"") -> bytes | None:
        """Ask for the *size* bytes of a setting, or set it to *data* and return the verdict."""
        if self.civ_address is None:
            return None
        if data:
            return self._ask_radio(self.civ_address, command + data, len(icom_civ.ACCEPTED))
        found = self._ask_radio(self.civ_address, command, len(command) + size)
        return found[len(command) :] if found and found.startswith(command) else None

    def get_filter(self) -> IcomFilter | None:
        """Mode and FIL1-3 of an Icom radio; None if it gives no usable answer."""
        return icom_civ.parse_filter(self._civ(icom_civ.SELECTED_MODE, size=3))

    def set_filter(self, now: IcomFilter, number: int) -> bool:
        """Choose FIL *number*, keeping the mode in *now*.  True if the radio accepted it."""
        data = bytes((now.mode, now.data, number))
        return self._civ(icom_civ.SELECTED_MODE, data=data) == icom_civ.ACCEPTED

    def get_filter_width(self, now: IcomFilter) -> int | None:
        """Width in Hz of the filter in *now*, asked from the radio, not Hamlib's cache."""
        if now.width_limits is None:
            return now.fixed_width
        data = self._civ(icom_civ.WIDTH, size=1)
        if data is None or len(data) != 1 or not data.hex().isdecimal():
            return None
        return now.step_width(int(data.hex()))

    def set_filter_width(self, now: IcomFilter, hz: int) -> bool:
        """Set the width of the filter in *now*.  True if the radio accepted it."""
        step = bytes.fromhex(f"{now.width_step(hz):02d}")
        return self._civ(icom_civ.WIDTH, data=step) == icom_civ.ACCEPTED

    def get_clock(self) -> datetime | None:
        """The radio's date and time, to the minute; None if they are not a valid date.

        Raises ``ClockUnsupportedError``, or ``OSError`` when the radio does not answer.
        """
        resp = self._send_command("+\\get_clock")
        rprt = self._rprt(resp)
        if rprt in _RPRT_UNSUPPORTED:
            raise ClockUnsupportedError
        if rprt != 0:
            raise TimeoutError(f"the radio did not answer (RPRT {rprt})")
        m = _CLOCK_RE.search(resp.replace("\r", ""))
        if m is None:
            return None
        year, month, day, hour, minute = (int(g) for g in m.group(1, 2, 3, 4, 5))
        offset = timedelta(hours=int(m[7]), minutes=int(m[8])) * (-1 if m[6] == "-" else 1)
        try:
            return datetime(year, month, day, hour, minute, tzinfo=timezone(offset))
        except ValueError:
            return None  # a radio that lost its clock can answer e.g. 0000-00-00

    def set_clock(self, when: datetime) -> bool:
        """Set date, time and UTC offset from the aware *when* (no seconds).

        True means that Hamlib reported no error, which it also does when only the date was
        taken: read the clock back.  Raises like ``get_clock``.
        """
        rprt = self._rprt(self._send_command(f"+\\set_clock {when:%Y-%m-%dT%H:%M%z}"))
        if rprt in _RPRT_UNSUPPORTED:
            raise ClockUnsupportedError
        return rprt == 0

    def _connected_clients(self) -> list[str] | None:
        """Return process names of external clients connected to the rigctld port."""
        try:
            conns = psutil.net_connections(kind="tcp")
        except psutil.AccessDenied:
            return None
        our_pid = os.getpid()
        names: list[str] = []
        for c in conns:
            if not (c.raddr and c.raddr.port == self.port and c.status == psutil.CONN_ESTABLISHED):
                continue
            if c.pid == our_pid:
                continue
            try:
                name = psutil.Process(c.pid).name().removesuffix(".exe") if c.pid else "?"
            except psutil.NoSuchProcess, psutil.AccessDenied:
                name = "?"
            names.append(_CLIENT_ALIASES.get(name, name))
        return names

    def connections(self) -> list[dict]:
        status = "open" if self._sock else "closed"
        clients = self._connected_clients() if self._sock else None
        conn: dict = {
            "label": "rigctld",
            "kind": "tcp",
            "status": status,
            "address": f"{self.host}:{self.port}",
        }
        if clients is not None:
            conn["clients"] = clients
        return [conn]

    def __str__(self) -> str:
        return f"rigctld@{self.host}:{self.port}"
