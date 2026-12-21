"""How aprsd message objects look in the Messages panel."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

from rigtop.text import strip_terminal_codes

if TYPE_CHECKING:
    from rigtop.sinks.tui import MessageBuffer

_MARK = {"acked": " ✓", "rejected": " ✗ rejected", "expired": " ✗ no ack", "failed": " ✗ failed"}


def _clean(text: str) -> str:
    """One display line from service-supplied text: no escape sequences, no control characters
    and no line breaks (they would corrupt the terminal or split the row)."""
    text = strip_terminal_codes(text)
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ")


def message_row(m: dict) -> tuple[str, str, str, str]:
    """(id, direction "tx"/"rx", peer, display line) for one aprsd message object."""
    try:
        when = datetime.datetime.fromisoformat(str(m.get("created", ""))).astimezone()
        ts = when.strftime("%H:%M:%S")
    except ValueError:
        ts = "--:--:--"
    msg_id = str(m.get("id", ""))
    # Text from the service reaches the terminal: drop escape sequences and control characters.
    peer = _clean(str(m.get("peer", "?")))
    text = _clean(str(m.get("text", "")))
    if m.get("direction") == "out":
        tag = f"{{{m['msgno']}}}" if m.get("msgno") else ""
        return msg_id, "tx", peer, f"{ts}  >{peer}: {text}{tag}{_MARK.get(m.get('state'), '')}"
    return msg_id, "rx", peer, f"{ts}  {peer}> {text}"


def show_messages(buffer: MessageBuffer, messages: list[dict]) -> None:
    """Replace the panel contents with aprsd message objects (oldest first)."""
    buffer.replace_rows([message_row(m) for m in messages])
