"""rigtop's console output must survive a non-UTF-8 stdout (Windows pipes default to cp1252).

Mock/stream based: no subprocess, no parsing of printed output.
"""

from __future__ import annotations

import io
import sys

import pytest

from rigtop import cli
from rigtop.cli import force_utf8_output


def _cp1252_stream() -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_helper_makes_a_cp1252_stream_accept_the_banner_characters(monkeypatch):
    stream = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", _cp1252_stream())
    force_utf8_output()
    stream.write("Ready \u2713 \u2014 \u2192")
    stream.flush()
    assert stream.buffer.getvalue().decode("utf-8") == "Ready \u2713 \u2014 \u2192"


def test_without_the_helper_that_stream_would_have_failed():
    # Guards the guard: proves the cp1252 stream really rejects the character.
    stream = _cp1252_stream()
    try:
        stream.write("\u2713")
        stream.flush()
    except UnicodeEncodeError:
        return
    raise AssertionError("cp1252 stream unexpectedly accepted the check mark")


def test_streams_without_reconfigure_are_left_alone(monkeypatch):
    class Bare:
        def write(self, _):
            return 0

    monkeypatch.setattr(sys, "stdout", Bare())
    monkeypatch.setattr(sys, "stderr", Bare())
    force_utf8_output()  # must not raise


def test_main_forces_utf8_before_it_does_anything_else(monkeypatch):
    calls: list[str] = []

    class Stop(Exception):
        pass

    def fake_build_parser():
        calls.append("build_parser")
        raise Stop

    monkeypatch.setattr(cli, "force_utf8_output", lambda: calls.append("force_utf8_output"))
    monkeypatch.setattr(cli, "build_parser", fake_build_parser)
    with pytest.raises(Stop):
        cli.main()
    assert calls == ["force_utf8_output", "build_parser"]
