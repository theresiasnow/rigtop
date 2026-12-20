"""The shared `logs` fixture collects message text only, so a timestamp can never match a probe."""

from __future__ import annotations

from loguru import logger

PROBE = "59.12"  # the 2-decimal probe of a sentinel coordinate (59.123456)


def _at_59_123_seconds(record: dict) -> None:
    record["time"] = record["time"].replace(second=59, microsecond=123000)


def test_the_full_line_can_collide_with_a_probe_but_the_fixture_text_cannot(logs):
    full: list[str] = []
    sink = logger.add(lambda m: full.append(str(m)), level=0)  # the old, formatted-line capture
    try:
        logger.patch(_at_59_123_seconds).info("hello")
    finally:
        logger.remove(sink)
    assert any(PROBE in line for line in full)  # a clock at xx:xx:59.123 puts the probe in the line
    assert logs == ["hello"]  # the fixture sees the message only
    assert not any(PROBE in line for line in logs)


def test_the_fixture_collects_every_level_and_nothing_else(logs):
    logger.debug("d {}", 1)
    logger.warning("w")
    assert logs == ["d 1", "w"]
