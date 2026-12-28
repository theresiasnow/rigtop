"""The IC-705's own GPS fix, read with CI-V command 23 00 through rigctld's ``send_raw``.

Hamlib has no command for a rig's GPS position (4.7.2 leaves ``get_position`` unanswered), but
rigctld passes a raw CI-V frame on over the session RigTop already has. The frame only reads.

Layout: "MY position data", IC-705 CI-V Reference Guide p. 25 (digits drawn on p. 21). 27 bytes,
BCD: latitude 5 (dd mm.mmm, then 1 = north), longitude 6 (ddd mm.mmm, then 1 = east), altitude 4
(0.1 m, then 1 = minus; FF = none), course 2, speed 3, UTC 7 (yyyymmddHHMMSS).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime

# FD ends the reply. A4 is the IC-705's default CI-V address, E0 the controller's.
READ_POSITION = "+\\send_raw 0xFD 0xFE:0xFE:0xA4:0xE0:0x23:0x00:0xFD"
_HEADER = bytes.fromhex("fefee0a42300")
_LENGTH = 27
_ANSWER = re.compile(r"^Send raw answer:((?: 0x[0-9a-f]{2})+)\s*$", re.MULTILINE | re.IGNORECASE)


@dataclass(frozen=True)
class IcomFix:
    lat: float
    lon: float
    alt: float | None
    utc: datetime  # the GPS time: it stands still when the radio only repeats an old position


def reply_data(resp: str) -> bytes | None:
    """The 27 data bytes in rigctld's answer; None if it holds anything but a position reply.

    rigctld returns the first frame it sees, which can also be our own question (CI-V USB Echo
    Back is on) or a frame the radio sent by itself (the dial was turned).
    """
    match = _ANSWER.search(resp)
    if match is None:
        return None
    frame = bytes(int(token, 16) for token in match[1].split())
    if len(frame) != len(_HEADER) + _LENGTH + 1 or not frame.startswith(_HEADER):
        return None
    return frame[len(_HEADER) : -1] if frame[-1] == 0xFD else None


def _angle(digits: str, degree_digits: int, limit: int) -> float | None:
    """``digits`` is degrees, mm.mmm, two fixed zeros, then 1 for north/east or 0."""
    degrees, minutes = int(digits[:degree_digits]), int(digits[degree_digits:-3]) / 1000
    value = degrees + minutes / 60
    if digits[-3:] not in ("000", "001") or minutes >= 60 or value > limit:
        return None
    return value if digits[-1] == "1" else -value


def decode(data: bytes | None) -> IcomFix | None:
    """The fix, or None when the radio has none (FF bytes) or a field makes no sense."""
    if data is None:
        return None
    text = data.hex()
    lat_lon, alt, utc = text[:22], text[22:30], text[40:]
    if not (lat_lon + utc).isdecimal():
        return None
    lat, lon = _angle(lat_lon[:10], 2, 90), _angle(lat_lon[10:], 4, 180)
    if lat is None or lon is None or (lat == 0 and lon == 0):
        return None
    try:
        when = datetime.strptime(utc, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    metres = None
    if alt.isdecimal() and alt[6:] in ("00", "01"):
        metres = int(alt[:6]) / 10 * (-1 if alt[7] == "1" else 1)
    return IcomFix(lat, lon, metres, when)
