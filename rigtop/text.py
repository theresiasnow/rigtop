"""Cleaning text from outside rigtop before it reaches the terminal."""

from __future__ import annotations

import re

_ANSI_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")


def strip_terminal_codes(text: str) -> str:
    """Drop ANSI escape sequences and control characters. Tabs and line breaks are kept."""
    return _CTRL_RE.sub("", _ANSI_RE.sub("", text))


def one_line(text: str) -> str:
    """One display line: no terminal codes, and tabs and line breaks become spaces."""
    text = strip_terminal_codes(text)
    return text.replace("\r", " ").replace("\n", " ").replace("\t", " ")
