"""Fixtures shared by several test modules."""

from __future__ import annotations

import pytest
from loguru import logger


@pytest.fixture
def logs():
    """The message text of every line loguru emits at any level while the test runs.

    Only `record["message"]`, never the formatted line: that starts with a `HH:mm:ss.SSS`
    timestamp, which can contain digits a test searches for (a 59.123 s clock reads "59.12").
    """
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(m.record["message"]), level=0, format="{message}")
    yield lines
    logger.remove(sink)
