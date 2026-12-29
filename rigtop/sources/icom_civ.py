"""FIL1-FIL3 and the filter width of an Icom radio, as CI-V frames for rigctld's ``send_raw``.

Hamlib (4.7.2) can choose FIL1-3 (as passband 1-3) but not tell which one is in use, ignores the
radio's answer when it sets a width, and answers a read just after a change from its cache. So
RigTop asks the radio itself.

* ``26 00``: mode, data mode and filter number of the selected VFO.
* ``1A 03``: width of the filter in use, as a step number in BCD. FM widths are fixed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Hamlib model -> the radio's default CI-V address. Both radios use the frames above.
CIV_ADDRESSES = {3073: 0x94, 3085: 0xA4}  # IC-7300, IC-705

SELECTED_MODE = bytes((0x26, 0x00))
WIDTH = bytes((0x1A, 0x03))
ACCEPTED = b"\xfb"
REFUSED = b"\xfa"

_CONTROLLER = 0xE0
_AM = 0x02
_RTTY = (0x04, 0x08)
_FM = 0x05
_FIXED = (_FM, 0x06, 0x17)  # FM, WFM, DV
_ANSWER = re.compile(r"^Send raw answer:((?: 0x[0-9a-f]{2})+)\s*$", re.MULTILINE | re.IGNORECASE)


@dataclass(frozen=True)
class IcomFilter:
    mode: int  # Icom's mode number
    data: int  # 0 = data mode off
    number: int  # 1-3

    @property
    def width_limits(self) -> tuple[int, int] | None:
        """Narrowest and widest in Hz; None where the width cannot be changed."""
        if self.mode in _FIXED:
            return None
        if self.mode == _AM:
            return 200, 10_000
        return 50, 2700 if self.mode in _RTTY else 3600

    @property
    def fixed_width(self) -> int | None:
        return {1: 15_000, 2: 10_000, 3: 7000}[self.number] if self.mode == _FM else None

    def width_step(self, hz: int) -> int:
        """The step nearest to *hz*, which must be within ``width_limits``."""
        if self.mode == _AM:
            return (hz + 100) // 200 - 1
        return (hz + 25) // 50 - 1 if hz <= 500 else (hz + 50) // 100 + 4

    def step_width(self, step: int) -> int:
        if self.mode == _AM:
            return (step + 1) * 200
        return (step + 1) * 50 if step < 10 else (step - 4) * 100


def parse_filter(data: bytes | None) -> IcomFilter | None:
    if data is None or len(data) != 3 or data[2] not in (1, 2, 3):
        return None
    return IcomFilter(*data)


def _frame(address: int, body: bytes) -> bytes:
    return bytes((0xFE, 0xFE, address, _CONTROLLER)) + body + b"\xfd"


def question(address: int, body: bytes, echoed_size: int | None = None) -> str:
    """The rigctld command that sends *body* and returns what the radio sends back.

    Normally rigctld returns the first frame it sees. With CI-V USB Echo Back on that is our own
    question, and the answer is left over for the next command to trip on. So for such a radio
    give the size of the expected answer's body: rigctld then reads the echo and the answer.
    """
    frame = _frame(address, body)
    until = "0xFD" if echoed_size is None else len(frame) + len(_frame(0, b"")) + echoed_size
    return f"+\\send_raw {until} " + ":".join(f"0x{b:02X}" for b in frame)


def raw_answer(resp: str) -> bytes | None:
    """The bytes in rigctld's answer to ``send_raw``, whoever sent them."""
    match = _ANSWER.search(resp)
    return bytes(int(token, 16) for token in match[1].split()) if match else None


def is_echo(resp: str, address: int, body: bytes) -> bool:
    return raw_answer(resp) == _frame(address, body)


def answer(resp: str, address: int, asked: bytes) -> bytes | None:
    """The body of the radio's frame to us, after the echo of *asked* if there is one, or None.

    What rigctld returns can also be a frame the radio sends to everybody (the dial was turned).
    """
    data = (raw_answer(resp) or b"").removeprefix(_frame(address, asked))
    header = bytes((0xFE, 0xFE, _CONTROLLER, address))
    if not data.startswith(header) or data.find(b"\xfd") != len(data) - 1:
        return None
    return data[len(header) : -1]
